"""
The cluster of the ``ecs`` fixture: an ECS cluster whose capacity is the EC2 instances of an
Auto Scaling group. The fixture uses :class:`ECSCluster` to wait until the hosts join the cluster
and, on teardown, to stop the tasks that tests left running. The tasks of the cluster's services
are left to ``terraform destroy``, which deletes the services.
"""

import logging
import time
from typing import Any, Dict, List, Set

from botocore.client import BaseClient
from botocore.exceptions import WaiterError

LOG = logging.getLogger(__name__)

# How long the hosts may take to join the cluster after terraform apply. Terraform returns once
# the Auto Scaling group's instances are in service; the ECS agent registers a minute or two after.
DEFAULT_READY_TIMEOUT = 600
DEFAULT_POLL_INTERVAL = 10
# How long stopped tasks may take to reach STOPPED: ECS sends SIGTERM, then SIGKILL after the
# container's stop timeout (30 seconds by default).
DEFAULT_STOP_TIMEOUT = 600
DEFAULT_STOP_REASON = (
    "Stopped by pytest-infrahouse's ecs fixture before terraform destroy"
)
# DescribeContainerInstances and DescribeTasks accept at most 100 ARNs per call.
DESCRIBE_BATCH_SIZE = 100
# DescribeServices accepts at most 10 services per call.
DESCRIBE_SERVICES_BATCH_SIZE = 10
# ECS sets a task's group to "service:<name>" when a service runs it.
SERVICE_GROUP_PREFIX = "service:"


class ECSClusterNotReadyError(TimeoutError):
    """
    The hosts of the Auto Scaling group didn't all become ACTIVE container instances of the
    cluster, with their agent connected, within the time allowed.
    """


class ECSTasksNotStoppedError(TimeoutError):
    """
    Tasks of the cluster that were asked to stop weren't all STOPPED within the time allowed.
    """


class ECSCluster:
    """
    An ECS cluster whose capacity is the EC2 instances of an Auto Scaling group: its hosts.

    :param ecs_client: boto3 ECS client. Create it with the plugin's ``ECS_CLIENT_CONFIG``, so
        throttled calls are retried.
    :param autoscaling_client: boto3 Auto Scaling client.
    :param cluster_name: Name of the ECS cluster.
    :param autoscaling_group_name: Name of the Auto Scaling group of the cluster's hosts.
    """

    def __init__(
        self,
        ecs_client: BaseClient,
        autoscaling_client: BaseClient,
        cluster_name: str,
        autoscaling_group_name: str,
    ):
        self._ecs_client = ecs_client
        self._autoscaling_client = autoscaling_client
        self._cluster_name = cluster_name
        self._autoscaling_group_name = autoscaling_group_name

    # --- Public properties ---

    @property
    def service_task_definition_families(self) -> List[str]:
        """
        :return: Task definition families of the cluster's services, sorted. ``terraform destroy``
            deregisters a service's task definition but doesn't delete it, so the fixture has
            ``cleanup_ecs_task_definitions`` delete these families after the destroy.
        """
        service_arns = [
            arn
            for page in self._ecs_client.get_paginator("list_services").paginate(
                cluster=self._cluster_name
            )
            for arn in page["serviceArns"]
        ]
        families = set()
        for start in range(0, len(service_arns), DESCRIBE_SERVICES_BATCH_SIZE):
            for service in self._ecs_client.describe_services(
                cluster=self._cluster_name,
                services=service_arns[start : start + DESCRIBE_SERVICES_BATCH_SIZE],
            )["services"]:
                families.add(
                    self._ecs_client.describe_task_definition(
                        taskDefinition=service["taskDefinition"]
                    )["taskDefinition"]["family"]
                )
        return sorted(families)

    # --- Public methods ---

    def stop_tasks(
        self, reason: str = DEFAULT_STOP_REASON, timeout: int = DEFAULT_STOP_TIMEOUT
    ) -> List[str]:
        """
        Stop every task of the cluster whose desired status is RUNNING and that no service runs,
        and wait until they are all STOPPED. A service's tasks are left alone: the service would
        start new ones, and ``terraform destroy`` deletes the service and its tasks.

        :param reason: Reason ECS records as the tasks' ``stoppedReason``.
        :param timeout: How many seconds the tasks may take to stop. They are checked right after
            ``StopTask``, then every ``DEFAULT_POLL_INTERVAL`` seconds.
        :return: ARNs of the tasks it stopped, empty if no task outside a service was running.
        :raise ECSTasksNotStoppedError: if a task is not STOPPED after ``timeout`` seconds. It
            names the cluster and every task not STOPPED, with its last status, and is chained
            from botocore's ``WaiterError``.
        """
        task_arns = self._standalone_task_arns
        for arn in task_arns:
            LOG.info("Stopping task %s of cluster %s", arn, self._cluster_name)
            self._ecs_client.stop_task(
                cluster=self._cluster_name, task=arn, reason=reason
            )

        waiter = self._ecs_client.get_waiter("tasks_stopped")
        try:
            for start in range(0, len(task_arns), DESCRIBE_BATCH_SIZE):
                waiter.wait(
                    cluster=self._cluster_name,
                    tasks=task_arns[start : start + DESCRIBE_BATCH_SIZE],
                    WaiterConfig={
                        "Delay": DEFAULT_POLL_INTERVAL,
                        "MaxAttempts": max(1, timeout // DEFAULT_POLL_INTERVAL),
                    },
                )
        except WaiterError as err:
            raise ECSTasksNotStoppedError(
                f"After {timeout} seconds, tasks of cluster {self._cluster_name} are not "
                f"STOPPED: {', '.join(self._describe_not_stopped(task_arns))}"
            ) from err
        if task_arns:
            LOG.info(
                "Stopped %d task(s) of cluster %s", len(task_arns), self._cluster_name
            )
        return task_arns

    def wait_until_ready(
        self,
        timeout: int = DEFAULT_READY_TIMEOUT,
        poll_interval: int = DEFAULT_POLL_INTERVAL,
    ) -> None:
        """
        Wait until the Auto Scaling group has its desired number of hosts in service and every
        host is an ACTIVE container instance of the cluster with its agent connected.

        :param timeout: How many seconds the hosts may take.
        :param poll_interval: How many seconds to wait between checks.
        :raise ECSClusterNotReadyError: if the hosts aren't ready after ``timeout`` seconds.
        """
        deadline = time.monotonic() + timeout
        while True:
            group = self._group
            hosts = {
                instance["InstanceId"]
                for instance in group["Instances"]
                if instance["LifecycleState"] == "InService"
            }
            not_ready = hosts - self._ready_instance_ids
            if len(hosts) == group["DesiredCapacity"] and not not_ready:
                LOG.info(
                    "Hosts %s are ACTIVE container instances of cluster %s",
                    sorted(hosts),
                    self._cluster_name,
                )
                return
            if time.monotonic() >= deadline:
                raise ECSClusterNotReadyError(
                    f"After {timeout} seconds, Auto Scaling group "
                    f"{self._autoscaling_group_name} has {len(hosts)} of "
                    f"{group['DesiredCapacity']} hosts in service, and hosts "
                    f"{sorted(not_ready)} are not ACTIVE container instances of cluster "
                    f"{self._cluster_name} with a connected agent"
                )
            LOG.info(
                "Waiting for hosts of %s to join cluster %s: %d of %d in service, "
                "not ready: %s",
                self._autoscaling_group_name,
                self._cluster_name,
                len(hosts),
                group["DesiredCapacity"],
                sorted(not_ready),
            )
            time.sleep(poll_interval)

    # --- Private properties ---

    @property
    def _group(self) -> Dict[str, Any]:
        """
        :return: The Auto Scaling group, as ``DescribeAutoScalingGroups`` reports it.
        """
        return self._autoscaling_client.describe_auto_scaling_groups(
            AutoScalingGroupNames=[self._autoscaling_group_name]
        )["AutoScalingGroups"][0]

    @property
    def _ready_instance_ids(self) -> Set[str]:
        """
        :return: EC2 instance IDs of the cluster's ACTIVE container instances whose agent is
            connected.
        """
        arns = [
            arn
            for page in self._ecs_client.get_paginator(
                "list_container_instances"
            ).paginate(cluster=self._cluster_name, status="ACTIVE")
            for arn in page["containerInstanceArns"]
        ]
        ready = set()
        for start in range(0, len(arns), DESCRIBE_BATCH_SIZE):
            for container_instance in self._ecs_client.describe_container_instances(
                cluster=self._cluster_name,
                containerInstances=arns[start : start + DESCRIBE_BATCH_SIZE],
            )["containerInstances"]:
                if (
                    container_instance["status"] == "ACTIVE"
                    and container_instance["agentConnected"]
                ):
                    ready.add(container_instance["ec2InstanceId"])
        return ready

    @property
    def _standalone_task_arns(self) -> List[str]:
        """
        :return: ARNs of the cluster's tasks whose desired status is RUNNING and that no service
            runs: the tasks tests started.
        """
        running = [
            arn
            for page in self._ecs_client.get_paginator("list_tasks").paginate(
                cluster=self._cluster_name, desiredStatus="RUNNING"
            )
            for arn in page["taskArns"]
        ]
        standalone = []
        for start in range(0, len(running), DESCRIBE_BATCH_SIZE):
            standalone.extend(
                task["taskArn"]
                for task in self._ecs_client.describe_tasks(
                    cluster=self._cluster_name,
                    tasks=running[start : start + DESCRIBE_BATCH_SIZE],
                )["tasks"]
                if not task.get("group", "").startswith(SERVICE_GROUP_PREFIX)
            )
        return standalone

    # --- Private methods ---

    def _describe_not_stopped(self, task_arns: List[str]) -> List[str]:
        """
        Describe the tasks of a list that are not STOPPED.

        :param task_arns: ARNs of the cluster's tasks.
        :return: One description per task not STOPPED: its ARN and last status, or the reason
            ``DescribeTasks`` gave for not describing it.
        """
        not_stopped = []
        for start in range(0, len(task_arns), DESCRIBE_BATCH_SIZE):
            response = self._ecs_client.describe_tasks(
                cluster=self._cluster_name,
                tasks=task_arns[start : start + DESCRIBE_BATCH_SIZE],
            )
            not_stopped.extend(
                f"{task['taskArn']} ({task['lastStatus']})"
                for task in response["tasks"]
                if task["lastStatus"] != "STOPPED"
            )
            not_stopped.extend(
                f"{failure.get('arn')} ({failure.get('reason')})"
                for failure in response["failures"]
            )
        return not_stopped
