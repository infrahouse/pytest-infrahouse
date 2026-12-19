"""
Integration tests of the ``ecs`` fixture: InfraHouse's ECS module (``infrahouse/ecs/aws``), with its
hosts in the private subnets of ``service_network`` and its service behind a load balancer, named
in ``subzone``. Tests run their own tasks on the cluster's hosts.

The last test leaves a task running: the fixture's teardown must stop it before
``terraform destroy``, and leave the service's tasks to the destroy.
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
# Polls every 6 seconds, for up to 10 minutes: image pull, start and stop of a small task.
TASK_WAITER_CONFIG = {"Delay": 6, "MaxAttempts": 100}
# How long the exit-0 task runs: several polls, so the test sees it RUNNING.
TASK_RUN_SECONDS = 30
# How long the task test_task_left_running leaves behind runs: a day, longer than any session.
# The ecs fixture is session-scoped, so in CI's full suite its teardown comes after every other
# test file, more than an hour later, and the task must still be RUNNING for it to stop.
LEFT_RUNNING_SECONDS = 86400
# How long the service may take to be stable with a healthy target: the load balancer marks a new
# target healthy after its health checks pass, and the fixture yields before that.
SERVICE_READY_TIMEOUT = 600
SERVICE_POLL_INTERVAL = 15
# Task definitions and the empty cluster can be found by this tag if a test's cleanup fails.
TAGS = [{"key": "created_by_test", "value": "infrahouse/pytest-infrahouse/test_ecs"}]
# Values that pass every validation rule of data/ecs/variables.tf.
VALID_VARIABLES = {
    "region": "us-west-2",
    "environment": "test",
    "calling_test": "test_ecs.py",
    "subnet_public_ids": ["subnet-0123456789abcdef2", "subnet-0123456789abcdef3"],
    "subnet_private_ids": ["subnet-0123456789abcdef0", "subnet-0123456789abcdef1"],
    "zone_id": "Z0123456789ABCDEFGHIJ",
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
    for host in hosts:
        assert host["InstanceType"] == ecs["instance_type"]["value"]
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


def test_hosts_require_imdsv2(hosts: List[Dict[str, Any]]) -> None:
    """
    Every host requires IMDSv2: instance metadata only with a session token. The spec asks it of
    the hosts, and neither the ECS module's tests nor website-pod's check it, so this test catches
    a module version that drops it.
    """
    for host in hosts:
        assert host["MetadataOptions"]["HttpTokens"] == "required", (
            host["InstanceId"],
            host["MetadataOptions"],
        )


def test_service_is_running(
    ecs: Dict[str, Any], ecs_client: BaseClient, elbv2_client: BaseClient
) -> None:
    """
    The module's service is stable, with its desired number of tasks running, and its load
    balancer has a healthy target: requests reach the service on the cluster's hosts.
    """
    cluster_name = ecs["cluster_name"]["value"]
    service_name = ecs["service_name"]["value"]
    target_group_arn = ecs["target_group_arn"]["value"]
    deadline = time.monotonic() + SERVICE_READY_TIMEOUT
    while True:
        service = ecs_client.describe_services(
            cluster=cluster_name, services=[service_name]
        )["services"][0]
        healthy = [
            description["Target"]["Id"]
            for description in elbv2_client.describe_target_health(
                TargetGroupArn=target_group_arn
            )["TargetHealthDescriptions"]
            if description["TargetHealth"]["State"] == "healthy"
        ]
        stable = (
            service["status"] == "ACTIVE"
            and len(service["deployments"]) == 1
            and service["runningCount"] == service["desiredCount"] >= 1
        )
        if stable and healthy:
            return
        if time.monotonic() >= deadline:
            pytest.fail(
                f"After {SERVICE_READY_TIMEOUT} seconds, service {service_name} has "
                f"{service['runningCount']} of {service['desiredCount']} tasks running in "
                f"{len(service['deployments'])} deployment(s), and target group "
                f"{target_group_arn} has healthy targets {healthy}. Events: "
                f"{[event['message'] for event in service['events'][:5]]}"
            )
        time.sleep(SERVICE_POLL_INTERVAL)


def test_service_task_definition_families(
    ecs: Dict[str, Any], ecs_client: BaseClient, autoscaling_client: BaseClient
) -> None:
    """
    ``ECSCluster.service_task_definition_families`` names the task definition families of the
    cluster's services: the module's service and its CloudWatch agent daemon. ``terraform destroy``
    only deregisters them, so the fixture has ``cleanup_ecs_task_definitions`` delete them after it.
    """
    service_name = ecs["service_name"]["value"]
    cluster = ECSCluster(
        ecs_client,
        autoscaling_client,
        ecs["cluster_name"]["value"],
        ecs["autoscaling_group_name"]["value"],
    )
    families = cluster.service_task_definition_families
    service_count = len(
        ecs_client.list_services(cluster=ecs["cluster_name"]["value"])["serviceArns"]
    )
    assert service_name in families
    assert len(families) == service_count >= 2, families
    assert all(family.startswith(service_name) for family in families), families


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

    services = ecs_client.describe_services(
        cluster=ecs["cluster_arn"]["value"], services=[ecs["service_name"]["value"]]
    )["services"]
    assert [(service["serviceName"], service["status"]) for service in services] == [
        (ecs["service_name"]["value"], "ACTIVE")
    ]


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
    returns once the task is STOPPED. It leaves the tasks of the cluster's services alone: a
    service would start new ones, and ``terraform destroy`` deletes the services.
    """
    task = run_task(register_task_definition(["sleep", "3600"]))
    assert (
        task["lastStatus"] == "RUNNING"
    ), f"{task.get('stopCode')}: {task.get('stoppedReason')} {task['containers']}"
    service_task_arns = sorted(
        ecs_client.list_tasks(
            cluster=ecs["cluster_arn"]["value"],
            serviceName=ecs["service_name"]["value"],
            desiredStatus="RUNNING",
        )["taskArns"]
    )
    assert service_task_arns, "The module's service has no running task"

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
    service_tasks = ecs_client.describe_tasks(
        cluster=ecs["cluster_arn"]["value"], tasks=service_task_arns
    )["tasks"]
    assert sorted((t["taskArn"], t["desiredStatus"]) for t in service_tasks) == [
        (arn, "RUNNING") for arn in service_task_arns
    ]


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
            "subnet_public_ids",
            ["subnet-0123456789abcdef2"],
            "subnet_public_ids must name at least two subnets",
        ),
        (
            "service_name_prefix",
            "1-service",
            "service_name_prefix must start with a lowercase letter",
        ),
        (
            "service_name_prefix",
            "Pytest-ecs",
            "service_name_prefix must start with a lowercase letter",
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
