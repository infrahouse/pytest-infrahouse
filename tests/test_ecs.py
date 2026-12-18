"""
Integration tests of the ``ecs`` fixture: an ECS cluster whose capacity is the EC2 instances of an
Auto Scaling group, in the private subnets of ``service_network``.

The last test leaves a task running: the fixture's teardown must stop it before
``terraform destroy``.
"""

import time
from secrets import token_hex
from typing import Any, Callable, Dict, List

import boto3
import pytest
from botocore.client import BaseClient
from botocore.exceptions import WaiterError

from pytest_infrahouse.ecs_cluster import (
    ECSCluster,
    ECSClusterNotReadyError,
    ECSTasksNotStoppedError,
)
from pytest_infrahouse.plugin import ECS_CLIENT_CONFIG

# A small image from ECR Public. Docker Hub rate-limits image pulls from NAT addresses.
IMAGE = "public.ecr.aws/docker/library/busybox:1.37"
IMAGE_PARAMETER = (
    "/aws/service/ecs/optimized-ami/amazon-linux-2023/recommended/image_id"
)
# Polls every 6 seconds, for up to 10 minutes: image pull, start and stop of a small task.
TASK_WAITER_CONFIG = {"Delay": 6, "MaxAttempts": 100}
# How long the exit-0 task runs: several polls, so the test sees it RUNNING.
TASK_RUN_SECONDS = 30
# How long the task test_task_left_running leaves behind runs: a day, longer than any session.
# The ecs fixture is session-scoped, so in CI's full suite its teardown comes after every other
# test file, more than an hour later, and the task must still be RUNNING for it to stop.
LEFT_RUNNING_SECONDS = 86400
# How long the SSM agent of a new host may take to come online.
SSM_ONLINE_TIMEOUT = 600
SSM_POLL_INTERVAL = 15
# Task definitions and the empty cluster can be found by this tag if a test's cleanup fails.
TAGS = [{"key": "created_by_test", "value": "infrahouse/pytest-infrahouse/test_ecs"}]
# Values that pass every validation rule of data/ecs/variables.tf.
VALID_VARIABLES = {
    "region": "us-west-2",
    "environment": "test",
    "calling_test": "test_ecs.py",
    "subnet_private_ids": ["subnet-0123456789abcdef0", "subnet-0123456789abcdef1"],
}


@pytest.fixture()
def ecs_client(boto3_session: boto3.Session, aws_region: str) -> BaseClient:
    """
    :return: An ECS client with the test role's credentials, which retries throttled calls.
    """
    return boto3_session.client("ecs", region_name=aws_region, config=ECS_CLIENT_CONFIG)


@pytest.fixture()
def hosts(
    ecs: Dict[str, Any], autoscaling_client: BaseClient, ec2_client: BaseClient
) -> List[Dict[str, Any]]:
    """
    :return: The fixture's hosts, the instances of its Auto Scaling group, as
        ``DescribeInstances`` reports them.
    """
    group = autoscaling_client.describe_auto_scaling_groups(
        AutoScalingGroupNames=[ecs["autoscaling_group_name"]["value"]]
    )["AutoScalingGroups"][0]
    instance_ids = [instance["InstanceId"] for instance in group["Instances"]]
    assert (
        instance_ids
    ), f"Auto Scaling group {group['AutoScalingGroupName']} has no hosts"
    return [
        instance
        for reservation in ec2_client.describe_instances(InstanceIds=instance_ids)[
            "Reservations"
        ]
        for instance in reservation["Instances"]
    ]


@pytest.fixture()
def register_task_definition(
    ecs_client: BaseClient, cleanup_ecs_task_definitions: Callable[[str], None]
) -> Callable[[List[str]], str]:
    """
    Register task definitions of a new family, which ``cleanup_ecs_task_definitions`` deletes
    at the end of the session.

    :return: A function that takes a command for the busybox container, registers a revision
        that runs it, and returns the revision's ARN.
    """
    family = f"pytest-infrahouse-ecs-{token_hex(4)}"
    cleanup_ecs_task_definitions(family)

    def register(command: List[str]) -> str:
        return ecs_client.register_task_definition(
            family=family,
            containerDefinitions=[
                {
                    "name": "main",
                    "image": IMAGE,
                    "memory": 64,
                    "essential": True,
                    "command": command,
                }
            ],
            tags=TAGS,
        )["taskDefinition"]["taskDefinitionArn"]

    return register


@pytest.fixture()
def run_task(
    ecs: Dict[str, Any], ecs_client: BaseClient
) -> Callable[[str], Dict[str, Any]]:
    """
    :return: A function that runs one task of a task definition on the fixture's cluster, waits
        until the task is RUNNING or has stopped, and returns the task as ``DescribeTasks``
        reports it.
    """
    cluster_arn = ecs["cluster_arn"]["value"]

    def run(task_definition_arn: str) -> Dict[str, Any]:
        response = ecs_client.run_task(
            cluster=cluster_arn,
            taskDefinition=task_definition_arn,
            launchType="EC2",
            count=1,
        )
        assert response["failures"] == [], response["failures"]
        task_arn = response["tasks"][0]["taskArn"]
        # The waiter fails if the task stops before it runs, so check the task's status instead.
        for _ in range(TASK_WAITER_CONFIG["MaxAttempts"]):
            task = ecs_client.describe_tasks(cluster=cluster_arn, tasks=[task_arn])[
                "tasks"
            ][0]
            if task["lastStatus"] in ("RUNNING", "STOPPED"):
                return task
            time.sleep(TASK_WAITER_CONFIG["Delay"])
        pytest.fail(f"Task {task_arn} is still {task['lastStatus']}")

    return run


def test_hosts_are_ready_container_instances(
    ecs: Dict[str, Any], ecs_client: BaseClient, hosts: List[Dict[str, Any]]
) -> None:
    """
    Every host is an ACTIVE container instance of the cluster, with its agent connected.
    """
    assert len(hosts) == ecs["host_count"]["value"]
    cluster_name = ecs["cluster_name"]["value"]
    container_instance_arns = ecs_client.list_container_instances(cluster=cluster_name)[
        "containerInstanceArns"
    ]
    container_instances = ecs_client.describe_container_instances(
        cluster=cluster_name, containerInstances=container_instance_arns
    )["containerInstances"]

    assert sorted(ci["ec2InstanceId"] for ci in container_instances) == sorted(
        host["InstanceId"] for host in hosts
    )
    for container_instance in container_instances:
        assert container_instance["status"] == "ACTIVE", container_instance
        assert container_instance["agentConnected"] is True, container_instance
        print(
            f"\nContainer instance {container_instance['ec2InstanceId']} registered "
            + ", ".join(
                f"{resource['name']}={resource.get('integerValue')}"
                for resource in container_instance["registeredResources"]
                if resource["name"] in ("CPU", "MEMORY")
            )
        )


def test_hosts_configuration(
    ecs: Dict[str, Any],
    hosts: List[Dict[str, Any]],
    service_network: Dict[str, Any],
    ec2_client: BaseClient,
    iam_client: BaseClient,
    boto3_session: boto3.Session,
    aws_region: str,
) -> None:
    """
    The hosts run AWS's recommended ECS-optimized Amazon Linux 2023 image, require IMDSv2, have
    an encrypted root volume and no SSH key, accept no inbound traffic, run in the private
    subnets, carry the fixture's tags and have the fixture's instance role.
    """
    recommended_image_id = boto3_session.client(
        "ssm", region_name=aws_region
    ).get_parameter(Name=IMAGE_PARAMETER)["Parameter"]["Value"]
    assert ecs["image_id"]["value"] == recommended_image_id

    security_group_id = ecs["security_group_id"]["value"]
    security_group = ec2_client.describe_security_groups(GroupIds=[security_group_id])[
        "SecurityGroups"
    ][0]
    assert security_group["IpPermissions"] == []
    assert security_group["VpcId"] == service_network["vpc_id"]["value"]

    for host in hosts:
        assert host["ImageId"] == recommended_image_id
        assert host["InstanceType"] == ecs["instance_type"]["value"]
        assert host["MetadataOptions"]["HttpTokens"] == "required"
        assert "KeyName" not in host
        assert [group["GroupId"] for group in host["SecurityGroups"]] == [
            security_group_id
        ]
        assert host["SubnetId"] in service_network["subnet_private_ids"]["value"]

        tags = {tag["Key"]: tag["Value"] for tag in host.get("Tags", [])}
        assert tags["created_by_fixture"] == "infrahouse/pytest-infrahouse/ecs"
        assert tags["environment"] == "test"
        assert "created_by_test" in tags

        root_volume_ids = [
            mapping["Ebs"]["VolumeId"]
            for mapping in host["BlockDeviceMappings"]
            if mapping["DeviceName"] == host["RootDeviceName"]
        ]
        for volume in ec2_client.describe_volumes(VolumeIds=root_volume_ids)["Volumes"]:
            assert volume["Encrypted"] is True, volume

        profile_name = host["IamInstanceProfile"]["Arn"].split("/")[-1]
        roles = iam_client.get_instance_profile(InstanceProfileName=profile_name)[
            "InstanceProfile"
        ]["Roles"]
        assert [role["Arn"] for role in roles] == [ecs["instance_role_arn"]["value"]]


def test_hosts_are_managed_by_ssm(
    hosts: List[Dict[str, Any]], boto3_session: boto3.Session, aws_region: str
) -> None:
    """
    Every host's SSM agent is online: Session Manager and GuardDuty's automated runtime agent
    reach the hosts through SSM.
    """
    ssm_client = boto3_session.client("ssm", region_name=aws_region)
    instance_ids = sorted(host["InstanceId"] for host in hosts)
    deadline = time.monotonic() + SSM_ONLINE_TIMEOUT
    while True:
        online = sorted(
            info["InstanceId"]
            for info in ssm_client.describe_instance_information(
                Filters=[{"Key": "InstanceIds", "Values": instance_ids}]
            )["InstanceInformationList"]
            if info["PingStatus"] == "Online"
        )
        if online == instance_ids:
            return
        if time.monotonic() > deadline:
            pytest.fail(
                f"After {SSM_ONLINE_TIMEOUT} seconds, SSM reports {online} online "
                f"of hosts {instance_ids}"
            )
        time.sleep(SSM_POLL_INTERVAL)


def test_outputs_match_aws(
    ecs: Dict[str, Any],
    ecs_client: BaseClient,
    autoscaling_client: BaseClient,
    service_network: Dict[str, Any],
) -> None:
    """
    The fixture's outputs agree with what ECS and Auto Scaling report.
    """
    clusters = ecs_client.describe_clusters(clusters=[ecs["cluster_arn"]["value"]])[
        "clusters"
    ]
    assert [(c["clusterName"], c["status"]) for c in clusters] == [
        (ecs["cluster_name"]["value"], "ACTIVE")
    ]

    group = autoscaling_client.describe_auto_scaling_groups(
        AutoScalingGroupNames=[ecs["autoscaling_group_name"]["value"]]
    )["AutoScalingGroups"][0]
    host_count = ecs["host_count"]["value"]
    assert (group["MinSize"], group["MaxSize"], group["DesiredCapacity"]) == (
        host_count,
        host_count,
        host_count,
    )
    assert sorted(group["VPCZoneIdentifier"].split(",")) == sorted(
        ecs["subnet_ids"]["value"]
    )
    assert sorted(ecs["subnet_ids"]["value"]) == sorted(
        service_network["subnet_private_ids"]["value"]
    )


def test_task_runs_and_exits_zero(
    run_task: Callable[[str], Dict[str, Any]],
    register_task_definition: Callable[[List[str]], str],
    ecs: Dict[str, Any],
    ecs_client: BaseClient,
) -> None:
    """
    A task from a public.ecr.aws image runs on the cluster and exits 0.

    The container sleeps before it exits: a container that exits before ECS sees the task
    RUNNING stops the task with ``TaskFailedToStart``, even with exit code 0.
    """
    task = run_task(
        register_task_definition(["sh", "-c", f"sleep {TASK_RUN_SECONDS} && exit 0"])
    )
    assert (
        task["lastStatus"] == "RUNNING"
    ), f"{task.get('stopCode')}: {task.get('stoppedReason')} {task['containers']}"
    ecs_client.get_waiter("tasks_stopped").wait(
        cluster=ecs["cluster_arn"]["value"],
        tasks=[task["taskArn"]],
        WaiterConfig=TASK_WAITER_CONFIG,
    )
    task = ecs_client.describe_tasks(
        cluster=ecs["cluster_arn"]["value"], tasks=[task["taskArn"]]
    )["tasks"][0]
    stop = f"{task.get('stopCode')}: {task.get('stoppedReason')} {task['containers']}"
    assert task["stopCode"] == "EssentialContainerExited", stop
    assert [container["exitCode"] for container in task["containers"]] == [0], stop


def test_stop_tasks_stops_running_task(
    run_task: Callable[[str], Dict[str, Any]],
    register_task_definition: Callable[[List[str]], str],
    ecs: Dict[str, Any],
    ecs_client: BaseClient,
    autoscaling_client: BaseClient,
) -> None:
    """
    ``ECSCluster.stop_tasks()``, which the fixture's teardown calls, stops a running task and
    returns once the task is STOPPED.
    """
    task = run_task(register_task_definition(["sleep", "3600"]))
    assert (
        task["lastStatus"] == "RUNNING"
    ), f"{task.get('stopCode')}: {task.get('stoppedReason')} {task['containers']}"

    reason = "Stopped by test_stop_tasks_stops_running_task"
    cluster = ECSCluster(
        ecs_client,
        autoscaling_client,
        ecs["cluster_name"]["value"],
        ecs["autoscaling_group_name"]["value"],
    )
    assert cluster.stop_tasks(reason=reason) == [task["taskArn"]]

    task = ecs_client.describe_tasks(
        cluster=ecs["cluster_arn"]["value"], tasks=[task["taskArn"]]
    )["tasks"][0]
    assert task["lastStatus"] == "STOPPED", task
    assert task["stoppedReason"] == reason


def test_stop_tasks_times_out(
    run_task: Callable[[str], Dict[str, Any]],
    register_task_definition: Callable[[List[str]], str],
    ecs: Dict[str, Any],
    ecs_client: BaseClient,
    autoscaling_client: BaseClient,
) -> None:
    """
    ``ECSCluster.stop_tasks()`` raises ``ECSTasksNotStoppedError``, naming the cluster and the
    task, when a task isn't STOPPED within the time allowed.

    busybox ``sleep`` runs as PID 1, which ignores SIGTERM, so the task stops only when ECS kills
    it after the container's 30-second stop timeout. A timeout of 1 second is one check, right
    after ``StopTask``.
    """
    task = run_task(register_task_definition(["sleep", "3600"]))
    assert (
        task["lastStatus"] == "RUNNING"
    ), f"{task.get('stopCode')}: {task.get('stoppedReason')} {task['containers']}"

    cluster_name = ecs["cluster_name"]["value"]
    cluster = ECSCluster(
        ecs_client,
        autoscaling_client,
        cluster_name,
        ecs["autoscaling_group_name"]["value"],
    )
    with pytest.raises(ECSTasksNotStoppedError) as error:
        cluster.stop_tasks(timeout=1)
    assert isinstance(error.value, TimeoutError)
    assert isinstance(error.value.__cause__, WaiterError)
    assert cluster_name in str(error.value)
    assert task["taskArn"] in str(error.value)

    # The task was asked to stop and does, 30 seconds later: the next tests start without it.
    ecs_client.get_waiter("tasks_stopped").wait(
        cluster=ecs["cluster_arn"]["value"],
        tasks=[task["taskArn"]],
        WaiterConfig=TASK_WAITER_CONFIG,
    )


def test_wait_until_ready_times_out(
    ecs: Dict[str, Any], ecs_client: BaseClient, autoscaling_client: BaseClient
) -> None:
    """
    ``ECSCluster.wait_until_ready()`` raises ``ECSClusterNotReadyError`` when the group's hosts
    don't join the cluster within the bound: here, an empty cluster that the hosts never join.
    """
    empty_cluster_name = f"pytest-infrahouse-empty-{token_hex(4)}"
    ecs_client.create_cluster(clusterName=empty_cluster_name, tags=TAGS)
    try:
        cluster = ECSCluster(
            ecs_client,
            autoscaling_client,
            empty_cluster_name,
            ecs["autoscaling_group_name"]["value"],
        )
        with pytest.raises(ECSClusterNotReadyError) as error:
            cluster.wait_until_ready(timeout=10, poll_interval=5)
        assert empty_cluster_name in str(error.value)
        assert isinstance(error.value, TimeoutError)
    finally:
        ecs_client.delete_cluster(cluster=empty_cluster_name)


def test_valid_variables_pass(variables_plan: Callable) -> None:
    """
    Values within the module's rules pass its validation: the rules don't reject good input.
    """
    process = variables_plan("ecs").plan(VALID_VARIABLES)
    assert process.returncode == 0, process.stderr


@pytest.mark.parametrize(
    "name, value, message",
    [
        ("host_count", 0, "host_count must be between 1 and 10. Got: 0"),
        ("host_count", 11, "host_count must be between 1 and 10. Got: 11"),
        (
            "subnet_private_ids",
            [],
            "subnet_private_ids must name at least one subnet",
        ),
        (
            "cluster_name_prefix",
            "1-cluster",
            "cluster_name_prefix must start with a letter",
        ),
    ],
)
def test_invalid_variable_fails(
    variables_plan: Callable, name: str, value: Any, message: str
) -> None:
    """
    A value the module's rules reject fails at plan, with the rule's message, before Terraform
    creates anything.
    """
    plan = variables_plan("ecs")
    process = plan.plan({**VALID_VARIABLES, name: value})
    assert process.returncode != 0
    assert message in plan.message(process), process.stderr


def test_task_left_running(
    run_task: Callable[[str], Dict[str, Any]],
    register_task_definition: Callable[[List[str]], str],
) -> None:
    """
    Leave a task running. The ``ecs`` fixture's teardown stops it before ``terraform destroy``,
    so the session's teardown proves that a forgotten task doesn't break the destroy.
    The task runs for ``LEFT_RUNNING_SECONDS``, so it is still RUNNING when the session ends,
    however long the test files after this one take. Keep this test last in the file.
    """
    task = run_task(register_task_definition(["sleep", str(LEFT_RUNNING_SECONDS)]))
    assert (
        task["lastStatus"] == "RUNNING"
    ), f"{task.get('stopCode')}: {task.get('stoppedReason')} {task['containers']}"
