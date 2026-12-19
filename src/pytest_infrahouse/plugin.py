import json
import logging
import time
from contextlib import contextmanager
from datetime import timezone
from importlib.resources import as_file, files
from os import path as osp
from pathlib import Path
from textwrap import dedent
from typing import Any, Callable, Dict, Iterator, List, Optional

import boto3
import pytest
from botocore.client import BaseClient
from botocore.config import Config
from botocore.credentials import RefreshableCredentials
from botocore.exceptions import ClientError
from botocore.session import Session as BotocoreSession

from .ecs_cluster import ECSCluster
from .terraform import terraform_apply

AWS_DEFAULT_REGION = "us-east-1"
TEST_ZONE = "ci-cd.infrahouse.com"
LOG = logging.getLogger()

# GuardDuty endpoint ENIs can take several minutes to detach after the endpoint is deleted.
INJECTED_CLEANUP_TIMEOUT = 900
INJECTED_CLEANUP_POLL_INTERVAL = 10

# Deleting a family with dozens of revisions exceeds the ECS control-plane rate limit.
# Adaptive mode backs off and rate-limits the client after the first ThrottlingException.
ECS_CLIENT_CONFIG = Config(retries={"mode": "adaptive", "max_attempts": 10})
# DeleteTaskDefinitions accepts at most 10 ARNs per call.
ECS_DELETE_TASK_DEFINITIONS_BATCH_SIZE = 10


def pytest_addoption(parser):
    parser.addoption(
        "--keep-after",
        action="store_true",
        default=False,
        help="If specified, don't destroy Terraform resources.",
    )
    parser.addoption(
        "--test-role-arn",
        action="store",
        default=None,
        help=f"AWS IAM role ARN that will create resources. By default, don't assume any role.",
    )
    parser.addoption(
        "--test-role-duration",
        action="store",
        default=3600,
        help=(
            "Duration in seconds for the assumed role session. "
            "Max is 12h when assuming from long-term creds; "
            "if role chaining, AWS hard-limits to 3600 (1h)."
        ),
    )
    parser.addoption(
        "--test-zone-name",
        action="store",
        default=TEST_ZONE,
        help=f"Route53 DNS zone name. Needed for some fixtures like jumphost.",
    )
    parser.addoption(
        "--aws-region",
        action="store",
        default=AWS_DEFAULT_REGION,
        help=f"AWS regions. By default, {AWS_DEFAULT_REGION}.",
    )


@pytest.fixture(scope="session")
def keep_after(request):
    """
    Do not destroy Terraform resources after a test.
    """
    return request.config.getoption("--keep-after")


@pytest.fixture(scope="session")
def test_role_arn(request):
    return request.config.getoption("--test-role-arn")


@pytest.fixture(scope="session")
def test_role_duration(request):
    return int(request.config.getoption("--test-role-duration"))


@pytest.fixture(scope="session")
def test_zone_name(request):
    return request.config.getoption("--test-zone-name")


@pytest.fixture(scope="session")
def aws_region(request):
    return request.config.getoption("--aws-region")


@pytest.fixture(scope="session")
def boto3_session(test_role_arn, test_role_duration, aws_region):
    """
    Create a boto3 session with automatic credential refresh for long-running tests.

    If test_role_arn is provided, this will create a session that automatically
    refreshes credentials when they expire, allowing tests to run longer than
    the 1-hour limit imposed by role chaining.

    If starting from *chained* (temporary) credentials, caps DurationSeconds at 3600.

    Pins STS to the provided region and sets session region.
    """
    if not test_role_arn:
        # No role specified, use default credentials
        return boto3.Session(region_name=aws_region)

    # Helper: are we already using temp creds (i.e., chaining)?
    base_sts = boto3.client("sts", region_name=aws_region)
    caller = base_sts.get_caller_identity()  # does not require permissions beyond STS
    # Arn looks like: arn:aws:sts::<acct>:assumed-role/RoleName/SessionName
    arn = caller.get("Arn", "")
    is_chaining = ":assumed-role/" in arn

    # Enforce AWS limit under chaining
    max_allowed = 3600 if is_chaining else test_role_duration
    requested = int(test_role_duration)
    duration = min(requested, max_allowed)

    def _session_name() -> str:
        base = test_role_arn.split("/")[-1] or "pytest"
        # keep <=64 chars, add entropy
        suffix = str(int(time.time()))
        name = f"{base[:48]}-{suffix}"
        return name[:64]

    # Create a refresh function that will be called when credentials expire
    def refresh_credentials():
        LOG.info(
            "Refreshing credentials for role=%s (requested=%ss, chaining=%s → using=%ss)",
            test_role_arn,
            requested,
            is_chaining,
            duration,
        )
        resp = base_sts.assume_role(
            RoleArn=test_role_arn,
            RoleSessionName=_session_name(),
            DurationSeconds=duration,
        )
        credentials = resp["Credentials"]
        # Normalize to RFC3339 UTC with trailing Z
        exp = (
            credentials["Expiration"]
            .astimezone(timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
        return {
            "access_key": credentials["AccessKeyId"],
            "secret_key": credentials["SecretAccessKey"],
            "token": credentials["SessionToken"],
            "expiry_time": exp,
        }

    # Create refreshable credentials
    session_credentials = RefreshableCredentials.create_from_metadata(
        metadata=refresh_credentials(),
        refresh_using=refresh_credentials,
        method="sts-assume-role",
    )

    botocore_session = BotocoreSession()
    # Prefer explicit config vs defaults
    botocore_session.set_config_variable("region", aws_region)
    botocore_session.set_config_variable("sts_regional_endpoints", "regional")
    # Attach credentials (yes, this is private; stable in practice)
    botocore_session._credentials = session_credentials

    return boto3.Session(botocore_session=botocore_session, region_name=aws_region)


@pytest.fixture(scope="session")
def ec2_client(boto3_session, aws_region):
    return boto3_session.client("ec2", region_name=aws_region)


@pytest.fixture(scope="session")
def ec2_client_map(boto3_session):
    cache = {}

    def get(region):
        if region not in cache:
            cache[region] = boto3_session.client("ec2", region_name=region)
        return cache[region]

    return get


@pytest.fixture()
def route53_client(boto3_session, aws_region):
    return boto3_session.client("route53", region_name=aws_region)


@pytest.fixture()
def elbv2_client(boto3_session, aws_region):
    return boto3_session.client("elbv2", region_name=aws_region)


@pytest.fixture()
def autoscaling_client(boto3_session, aws_region):
    return boto3_session.client("autoscaling", region_name=aws_region)


@pytest.fixture()
def iam_client(boto3_session, aws_region):
    return boto3_session.client("iam", region_name=aws_region)


@pytest.fixture()
def secretsmanager_client(boto3_session, aws_region):
    return boto3_session.client("secretsmanager", region_name=aws_region)


@contextmanager
def terraform_data():
    with as_file(files("pytest_infrahouse.data.").joinpath("")) as datadir_path:
        yield datadir_path


@pytest.fixture(scope="session")
def service_network(request, keep_after, test_role_arn, aws_region, ec2_client):
    calling_test = osp.basename(request.node.path)
    with as_file(
        files("pytest_infrahouse").joinpath("data/service-network")
    ) as module_dir:
        # Create service network
        with open(osp.join(module_dir, "terraform.tfvars"), "w") as fp:
            fp.write(f'region = "{aws_region}"\n')
            fp.write(f'calling_test = "{calling_test}"\n')
            if test_role_arn:
                fp.write(f'role_arn = "{test_role_arn}"\n')
        with terraform_apply(
            module_dir,
            destroy_after=not keep_after,
            json_output=True,
            enable_trace=False,
        ) as tf_output:
            try:
                yield tf_output
            finally:
                if not keep_after:
                    _cleanup_injected_vpc_resources(
                        ec2_client, tf_output["vpc_id"]["value"]
                    )


@pytest.fixture(scope="session")
def instance_profile(request, keep_after, test_role_arn, aws_region):
    calling_test = osp.basename(request.node.path)
    with as_file(
        files("pytest_infrahouse").joinpath("data/instance-profile")
    ) as module_dir:
        with open(osp.join(module_dir, "terraform.tfvars"), "w") as fp:
            fp.write(f'region = "{aws_region}"\n')
            fp.write(f'calling_test = "{calling_test}"\n')
            if test_role_arn:
                fp.write(f'role_arn = "{test_role_arn}"\n')

        with terraform_apply(
            module_dir,
            destroy_after=not keep_after,
            json_output=True,
            enable_trace=False,
        ) as tf_output:
            yield tf_output


@pytest.fixture(scope="session")
def jumphost(
    request,
    service_network,
    keep_after,
    aws_region,
    subzone,
    test_role_arn,
):
    calling_test = osp.basename(request.node.path)
    subnet_public_ids = service_network["subnet_public_ids"]["value"]
    subnet_private_ids = service_network["subnet_private_ids"]["value"]
    test_zone_id = subzone["subzone_id"]["value"]

    with as_file(files("pytest_infrahouse").joinpath("data/jumphost")) as module_dir:
        with open(osp.join(module_dir, "terraform.tfvars"), "w") as fp:
            fp.write(f'region = "{aws_region}"\n')
            fp.write(f'calling_test = "{calling_test}"\n')
            fp.write(f"subnet_public_ids  = {json.dumps(subnet_public_ids)}\n")
            fp.write(f"subnet_private_ids = {json.dumps(subnet_private_ids)}\n")
            fp.write(f'test_zone_id = "{test_zone_id}"\n')
            if test_role_arn:
                fp.write(f'role_arn = "{test_role_arn}"\n')
        with terraform_apply(
            module_dir,
            destroy_after=not keep_after,
            json_output=True,
        ) as tf_output:
            yield tf_output


@pytest.fixture(scope="session")
def elasticsearch(
    request, service_network, keep_after, aws_region, test_role_arn, subzone
):
    calling_test = osp.basename(request.node.path)
    bootstrap_flag_file = ".bootstrapped"

    def cluster_bootstrapped(path: Path) -> bool:
        return path.joinpath(bootstrap_flag_file).exists()

    subnet_public_ids = service_network["subnet_public_ids"]["value"]
    internet_gateway_id = service_network["internet_gateway_id"]["value"]

    test_zone_id = subzone["subzone_id"]["value"]
    subdomain = subzone["subdomain"]["value"]

    with as_file(
        files("pytest_infrahouse").joinpath("data/elasticsearch")
    ) as module_dir:
        try:
            with open(osp.join(module_dir, "terraform.tfvars"), "w") as fp:
                fp.write(f'region = "{aws_region}"\n')
                fp.write(f'calling_test = "{calling_test}"\n')
                fp.write(f"subnet_public_ids  = {json.dumps(subnet_public_ids)}\n")
                fp.write(f'test_zone_id = "{test_zone_id}"\n')
                fp.write(f'internet_gateway_id = "{internet_gateway_id}"\n')
                fp.write(f'cluster_name = "main-cluster-{subdomain}"\n')
                fp.write(
                    f"bootstrap_mode = {str(not cluster_bootstrapped(module_dir)).lower()}\n"
                )
                if test_role_arn:
                    fp.write(f'role_arn = "{test_role_arn}"\n')

            with terraform_apply(
                module_dir,
                destroy_after=not keep_after,
                json_output=True,
            ):
                module_dir.joinpath(bootstrap_flag_file).touch()
                with open(osp.join(module_dir, "terraform.tfvars"), "w") as fp:
                    fp.write(f'region = "{aws_region}"\n')
                    fp.write(f'calling_test = "{calling_test}"\n')
                    fp.write(f"subnet_public_ids  = {json.dumps(subnet_public_ids)}\n")
                    fp.write(f'test_zone_id = "{test_zone_id}"\n')
                    fp.write(f'internet_gateway_id = "{internet_gateway_id}"\n')
                    fp.write(f'cluster_name = "main-cluster-{subdomain}"\n')
                    fp.write(
                        f"bootstrap_mode = {str(not cluster_bootstrapped(module_dir)).lower()}\n"
                    )
                    if test_role_arn:
                        fp.write(f'role_arn = "{test_role_arn}"\n')
                with terraform_apply(
                    module_dir,
                    destroy_after=not keep_after,
                    json_output=True,
                ) as tf_output:
                    yield tf_output
        finally:
            if not keep_after:
                module_dir.joinpath(bootstrap_flag_file).unlink(missing_ok=True)


@pytest.fixture(scope="session")
def postgres(request, service_network, keep_after, aws_region, test_role_arn):
    """
    Create a PostgreSQL RDS instance for testing database operations.

    This fixture provides a fully configured PostgreSQL RDS instance running
    in private subnets with proper security group configuration.

    Returns:
        dict: Terraform outputs including:
            - endpoint: Full connection endpoint (host:port)
            - address: Database hostname
            - port: Database port
            - database_name: Default database name
            - master_username: Master username
            - master_password: Master password (sensitive)
            - secret_arn: ARN of Secrets Manager secret with credentials
            - connection_string: PostgreSQL connection URI (sensitive)
    """
    calling_test = osp.basename(request.node.path)
    with as_file(files("pytest_infrahouse").joinpath("data/postgres")) as module_dir:
        with open(osp.join(module_dir, "terraform.tfvars"), "w") as fp:
            fp.write(f'region = "{aws_region}"\n')
            fp.write(f'calling_test = "{calling_test}"\n')
            fp.write(
                f'subnet_private_ids = {json.dumps(service_network["subnet_private_ids"]["value"])}\n'
            )
            fp.write(f'environment = "test"\n')
            if test_role_arn:
                fp.write(f'role_arn = "{test_role_arn}"\n')

        with terraform_apply(
            module_dir,
            destroy_after=not keep_after,
            json_output=True,
        ) as tf_output:
            yield tf_output


@pytest.fixture(scope="session")
def eks(
    request: pytest.FixtureRequest,
    service_network: Dict[str, Any],
    keep_after: bool,
    aws_region: str,
    test_role_arn: Optional[str],
) -> Iterator[Dict[str, Any]]:
    """
    Create an EKS cluster whose nodes are EC2 instances, in the private subnets of
    ``service_network``: a managed node group of two t3.medium nodes, 4 vCPUs in all. The IAM
    principal that creates the cluster, the test role, administers it through an EKS access entry;
    the cluster has no aws-auth ConfigMap. Its API endpoint is public, so the test reaches it from
    wherever it runs, and private, for the nodes.

    :param request: pytest's request, for the calling test's name.
    :param service_network: pytest-infrahouse's network, whose private subnets the cluster uses.
    :param keep_after: Don't destroy the cluster after the tests.
    :param aws_region: The Region to create the cluster in.
    :param test_role_arn: The role Terraform assumes, or ``None`` for the caller's credentials.
    :return: The Terraform outputs of ``data/eks``, as ``terraform output -json`` writes them:

        - ``cluster_name``: the cluster's name;
        - ``cluster_arn``: its ARN;
        - ``cluster_endpoint``: the URL of its Kubernetes API;
        - ``cluster_certificate_authority_data``: the base64-encoded certificate of the CA that
          signs the API's certificate;
        - ``kubernetes_version``: its Kubernetes version;
        - ``platform_version``: its EKS platform version;
        - ``node_group_name``: the name of its managed node group;
        - ``node_role_arn``: the ARN of the nodes' IAM role;
        - ``node_instance_type``: the nodes' EC2 instance type;
        - ``node_count``: the number of nodes.
    """
    calling_test = osp.basename(request.node.path)
    subnet_private_ids = service_network["subnet_private_ids"]["value"]
    with as_file(files("pytest_infrahouse").joinpath("data/eks")) as module_dir:
        with open(osp.join(module_dir, "terraform.tfvars"), "w") as fp:
            fp.write(f'region = "{aws_region}"\n')
            fp.write(f'calling_test = "{calling_test}"\n')
            fp.write('environment = "test"\n')
            fp.write(f"subnet_private_ids = {json.dumps(subnet_private_ids)}\n")
            if test_role_arn:
                fp.write(f'role_arn = "{test_role_arn}"\n')

        with terraform_apply(
            module_dir,
            destroy_after=not keep_after,
            json_output=True,
        ) as tf_output:
            yield tf_output


@pytest.fixture(scope="session")
def ecs(
    request: pytest.FixtureRequest,
    service_network: Dict[str, Any],
    subzone: Dict[str, Any],
    keep_after: bool,
    aws_region: str,
    test_role_arn: Optional[str],
    boto3_session: boto3.Session,
    cleanup_ecs_task_definitions: Callable[[str], None],
) -> Iterator[Dict[str, Any]]:
    """
    Create an ECS cluster with InfraHouse's ECS module, ``registry.infrahouse.com/infrahouse/ecs/aws``:
    EC2 container instances, ready to run tasks, and the module's service. The hosts are an Auto
    Scaling group in the private subnets of ``service_network``: one t3.small, 2 vCPUs. The service
    runs busybox's ``httpd`` behind an Application Load Balancer in the public subnets, with a DNS
    record and a certificate in ``subzone``. Tests run their own tasks on the hosts, with the EC2
    launch type, and register their task definition families with ``cleanup_ecs_task_definitions``,
    which deletes them.

    The fixture yields once every host is an ACTIVE container instance with its agent connected,
    and raises :class:`~pytest_infrahouse.ecs_cluster.ECSClusterNotReadyError` if that doesn't
    happen within :data:`~pytest_infrahouse.ecs_cluster.DEFAULT_READY_TIMEOUT` seconds. On
    teardown, before ``terraform destroy``, it stops the tasks that tests left running, and
    raises :class:`~pytest_infrahouse.ecs_cluster.ECSTasksNotStoppedError` if they aren't STOPPED
    within :data:`~pytest_infrahouse.ecs_cluster.DEFAULT_STOP_TIMEOUT` seconds; the destroy runs
    either way. The service's tasks are left to the destroy. ``terraform destroy`` only
    deregisters the task definitions of the module's services, so the fixture hands their families
    to ``cleanup_ecs_task_definitions``, which deletes them after the destroy.

    :param request: pytest's request, for the calling test's name.
    :param service_network: pytest-infrahouse's network: private subnets for the hosts, public
        subnets for the load balancer.
    :param subzone: pytest-infrahouse's DNS zone, for the service's record and certificate.
    :param keep_after: Don't stop the tasks or destroy the cluster after the tests.
    :param aws_region: The Region to create the cluster in.
    :param test_role_arn: The role Terraform assumes, or ``None`` for the caller's credentials.
    :param boto3_session: pytest-infrahouse's session, to wait for the hosts and stop the tasks.
    :param cleanup_ecs_task_definitions: pytest-infrahouse's cleanup of task definition families,
        for the families of the module's services. It runs after this fixture's teardown.
    :return: The Terraform outputs of ``data/ecs``, as ``terraform output -json`` writes them:

        - ``cluster_name``: the cluster's name;
        - ``cluster_arn``: its ARN;
        - ``service_name``: the name of the module's service;
        - ``autoscaling_group_name``: the name of the hosts' Auto Scaling group;
        - ``host_count``: the number of hosts;
        - ``instance_type``: the hosts' EC2 instance type;
        - ``subnet_ids``: the IDs of the hosts' subnets;
        - ``load_balancer_dns_name``: the DNS name of the service's load balancer;
        - ``dns_hostnames``: the service's hostnames in ``subzone``;
        - ``target_group_arn``: the ARN of the load balancer's target group of the service;
        - ``task_execution_role_arn``: the ARN of the service's task execution role.
    """
    calling_test = osp.basename(request.node.path)
    subnet_public_ids = service_network["subnet_public_ids"]["value"]
    subnet_private_ids = service_network["subnet_private_ids"]["value"]
    zone_id = subzone["subzone_id"]["value"]
    with as_file(files("pytest_infrahouse").joinpath("data/ecs")) as module_dir:
        with open(osp.join(module_dir, "terraform.tfvars"), "w") as fp:
            fp.write(f'region = "{aws_region}"\n')
            fp.write(f'calling_test = "{calling_test}"\n')
            fp.write('environment = "test"\n')
            fp.write(f"subnet_public_ids = {json.dumps(subnet_public_ids)}\n")
            fp.write(f"subnet_private_ids = {json.dumps(subnet_private_ids)}\n")
            fp.write(f'zone_id = "{zone_id}"\n')
            if test_role_arn:
                fp.write(f'role_arn = "{test_role_arn}"\n')

        with terraform_apply(
            module_dir,
            destroy_after=not keep_after,
            json_output=True,
        ) as tf_output:
            cluster = ECSCluster(
                boto3_session.client(
                    "ecs", region_name=aws_region, config=ECS_CLIENT_CONFIG
                ),
                boto3_session.client("autoscaling", region_name=aws_region),
                tf_output["cluster_name"]["value"],
                tf_output["autoscaling_group_name"]["value"],
            )
            try:
                cluster.wait_until_ready()
                for family in cluster.service_task_definition_families:
                    cleanup_ecs_task_definitions(family)
                yield tf_output
            finally:
                if not keep_after:
                    cluster.stop_tasks()


@pytest.fixture(scope="session")
def ses(request, aws_region, test_zone_name, test_role_arn, keep_after):
    calling_test = osp.basename(request.node.path)
    with as_file(files("pytest_infrahouse").joinpath("data/ses")) as module_dir:
        with open(osp.join(module_dir, "terraform.tfvars"), "w") as fp:
            fp.write(f'region = "{aws_region}"\n')
            fp.write(f'calling_test = "{calling_test}"\n')
            fp.write(f'test_zone = "{test_zone_name}"\n')
            if test_role_arn:
                fp.write(f'role_arn = "{test_role_arn}"\n')
    with terraform_apply(
        module_dir,
        destroy_after=not keep_after,
        json_output=True,
    ) as tf_output:
        yield tf_output


@pytest.fixture(scope="session")
def probe_role(request, aws_region, test_role_arn, keep_after):
    calling_test = osp.basename(request.node.path)
    with as_file(files("pytest_infrahouse").joinpath("data/probe-role")) as module_dir:
        with open(osp.join(module_dir, "terraform.tfvars"), "w") as fp:
            fp.write(f'region       = "{aws_region}"\n')
            fp.write(f'calling_test = "{calling_test}"\n')
            if test_role_arn:
                fp.write(f'role_arn     = "{test_role_arn}"\n')
                fp.write(f'trusted_arns = ["{test_role_arn}"]\n')

    with terraform_apply(
        module_dir,
        destroy_after=not keep_after,
        json_output=True,
    ) as tf_output:
        yield tf_output


@pytest.fixture(scope="session")
def subzone(
    request, test_role_arn, aws_region, test_zone_name, keep_after, boto3_session
):
    """
    Create DNS zone
    """
    calling_test = osp.basename(request.node.path)
    zone_id = None
    with as_file(files("pytest_infrahouse").joinpath("data/subzone")) as module_dir:
        with open(osp.join(module_dir, "terraform.tfvars"), "w") as fp:
            fp.write(dedent(f"""
                    parent_zone_name = "{test_zone_name}"
                    region           = "{aws_region}"
                    calling_test     = "{calling_test}"
                    """))
            if test_role_arn:
                fp.write(dedent(f"""
                        role_arn = "{test_role_arn}"
                        """))
    try:
        with terraform_apply(
            module_dir,
            destroy_after=not keep_after,
            json_output=True,
        ) as tf_output:
            zone_id = tf_output["subzone_id"]["value"]
            yield tf_output
            if not keep_after:
                _cleanup_dns_zone(zone_id, boto3_session.client("route53"))

    finally:
        if not keep_after and zone_id:
            _cleanup_dns_zone(zone_id, boto3_session.client("route53"))
            _delete_dns_zone(zone_id, boto3_session.client("route53"))


def _is_aws_injected(resource: dict) -> bool:
    """
    Check whether an EC2 resource was created by AWS rather than by a fixture.

    Every resource a fixture creates is stamped with the ``created_by_fixture``
    tag via provider default_tags, so a resource without the tag was injected
    by AWS (e.g. GuardDuty runtime monitoring).

    :param resource: Resource description as returned by EC2 describe calls.
    :return: True if the resource lacks the ``created_by_fixture`` tag.
    """
    return all(tag["Key"] != "created_by_fixture" for tag in resource.get("Tags", []))


def _cleanup_injected_vpc_resources(ec2_client: BaseClient, vpc_id: str) -> None:
    """
    Delete AWS-injected resources from a test VPC before ``terraform destroy``.

    Services like GuardDuty runtime monitoring instrument the VPC with an
    interface VPC endpoint and a managed security group. Terraform doesn't
    manage them, so they block subnet/VPC deletion with DependencyViolation
    and leave an orphaned VPC behind. Endpoints are deleted first because
    their ENIs reference the security group.

    :param ec2_client: boto3 EC2 client.
    :param vpc_id: ID of the VPC to clean up.
    :raise TimeoutError: if the injected resources are still present after
        ``INJECTED_CLEANUP_TIMEOUT`` seconds.
    """
    vpc_filter = [{"Name": "vpc-id", "Values": [vpc_id]}]

    endpoint_ids = [
        endpoint["VpcEndpointId"]
        for endpoint in ec2_client.describe_vpc_endpoints(Filters=vpc_filter)[
            "VpcEndpoints"
        ]
        if _is_aws_injected(endpoint)
    ]
    if endpoint_ids:
        LOG.info("Deleting AWS-injected VPC endpoints %s in %s", endpoint_ids, vpc_id)
        ec2_client.delete_vpc_endpoints(VpcEndpointIds=endpoint_ids)
        deadline = time.time() + INJECTED_CLEANUP_TIMEOUT
        while True:
            remaining = [
                endpoint["VpcEndpointId"]
                for endpoint in ec2_client.describe_vpc_endpoints(
                    Filters=[{"Name": "vpc-endpoint-id", "Values": endpoint_ids}]
                )["VpcEndpoints"]
                if endpoint["State"].lower()
                not in ("deleted", "failed", "rejected", "expired")
            ]
            if not remaining:
                break
            if time.time() > deadline:
                raise TimeoutError(
                    f"VPC endpoints {remaining} are still present "
                    f"after {INJECTED_CLEANUP_TIMEOUT} seconds"
                )
            LOG.info("Waiting for VPC endpoints %s to be deleted", remaining)
            time.sleep(INJECTED_CLEANUP_POLL_INTERVAL)

    group_ids = [
        group["GroupId"]
        for group in ec2_client.describe_security_groups(Filters=vpc_filter)[
            "SecurityGroups"
        ]
        if group["GroupName"] != "default" and _is_aws_injected(group)
    ]
    for group_id in group_ids:
        LOG.info("Deleting AWS-injected security group %s in %s", group_id, vpc_id)
        deadline = time.time() + INJECTED_CLEANUP_TIMEOUT
        while True:
            try:
                ec2_client.delete_security_group(GroupId=group_id)
                break
            except ClientError as e:
                if e.response["Error"]["Code"] == "InvalidGroup.NotFound":
                    break
                if (
                    e.response["Error"]["Code"] == "DependencyViolation"
                    and time.time() < deadline
                ):
                    # The endpoint ENIs referencing the group may still be detaching.
                    LOG.info(
                        "Security group %s is still in use. Retrying in %ds.",
                        group_id,
                        INJECTED_CLEANUP_POLL_INTERVAL,
                    )
                    time.sleep(INJECTED_CLEANUP_POLL_INTERVAL)
                    continue
                raise


def _delete_dns_zone(zone_id, route53_client):
    """
    Delete the zone itself
    """
    LOG.info(f"Cleaning up DNS zone {zone_id}")

    try:
        LOG.info(f"Deleting DNS zone {zone_id}")
        route53_client.delete_hosted_zone(Id=zone_id)
    except ClientError as e:
        if e.response["Error"]["Code"] == "NoSuchHostedZone":
            LOG.info(f"DNS zone {zone_id} does not exist, skipping cleanup")
        else:
            LOG.error(f"Failed to cleanup DNS zone {zone_id}: {e}")
            raise e


def _cleanup_dns_zone(zone_id, route53_client):
    """
    Delete all records in the DNS zone
    """
    LOG.info(f"Cleaning up DNS zone {zone_id}")

    try:
        paginator = route53_client.get_paginator("list_resource_record_sets")
        for page in paginator.paginate(HostedZoneId=zone_id):
            for record_set in page["ResourceRecordSets"]:
                if record_set["Type"] not in ["NS", "SOA"]:
                    LOG.info(
                        f"Deleting DNS record: {record_set['Name']} ({record_set['Type']})"
                    )
                    route53_client.change_resource_record_sets(
                        HostedZoneId=zone_id,
                        ChangeBatch={
                            "Changes": [
                                {"Action": "DELETE", "ResourceRecordSet": record_set}
                            ]
                        },
                    )

    except ClientError as e:
        if e.response["Error"]["Code"] == "NoSuchHostedZone":
            LOG.info(f"DNS zone {zone_id} does not exist, skipping cleanup")
        else:
            LOG.error(f"Failed to cleanup DNS zone {zone_id}: {e}")
            raise e


def _task_definition_family(task_definition_arn: str) -> str:
    """
    Extract the family name from an ECS task definition ARN.

    :param task_definition_arn: Task definition ARN, e.g.
        ``arn:aws:ecs:us-west-2:123456789012:task-definition/my-family:7``.
    :return: The family name, e.g. ``my-family``.
    """
    return task_definition_arn.partition("task-definition/")[2].rpartition(":")[0]


def _list_task_definition_arns(
    ecs_client: BaseClient, family: str, status: str
) -> List[str]:
    """
    List all task definition revisions of exactly one family.

    ECS treats ``familyPrefix`` as the full family name, so ``github-backup`` does
    not return ``github-backup-replica`` revisions. The exact-family filter is a
    guard in case that ever changes: this helper deletes what it lists.

    :param ecs_client: boto3 ECS client.
    :param family: Task definition family name.
    :param status: Revision status to list, ``ACTIVE`` or ``INACTIVE``.
    :return: ARNs of the family's revisions in the given status.
    """
    paginator = ecs_client.get_paginator("list_task_definitions")
    return [
        arn
        for page in paginator.paginate(familyPrefix=family, status=status)
        for arn in page["taskDefinitionArns"]
        if _task_definition_family(arn) == family
    ]


def _cleanup_ecs_task_definitions(ecs_client: BaseClient, family: str) -> None:
    """
    Deregister and delete all revisions of an ECS task definition family.

    ACTIVE revisions are deregistered first; INACTIVE ones already are.
    Then all revisions are deleted in batches of
    ``ECS_DELETE_TASK_DEFINITIONS_BATCH_SIZE``.

    Cleanup failures don't raise: if a call still fails after the client's
    retries, a warning names the revisions left behind. They are INACTIVE or
    ACTIVE task definitions, which cost nothing, and a cleanup error
    shouldn't fail a test session whose tests passed.

    :param ecs_client: boto3 ECS client. Create it with ``ECS_CLIENT_CONFIG``
        so throttled calls are retried.
    :param family: Task definition family name. Only revisions of exactly
        this family are deleted.
    """
    LOG.info("Cleaning up task definitions of family %s", family)
    try:
        active_arns = _list_task_definition_arns(ecs_client, family, "ACTIVE")
        inactive_arns = _list_task_definition_arns(ecs_client, family, "INACTIVE")
    except ClientError as err:
        LOG.warning(
            "Failed to list task definitions of family %s, leaving them behind: %s",
            family,
            err,
        )
        return

    # Revisions that are not deleted yet, in the order they are deleted.
    remaining = active_arns + inactive_arns
    try:
        for arn in active_arns:
            ecs_client.deregister_task_definition(taskDefinition=arn)
            LOG.info("Deregistered task definition %s", arn)

        while remaining:
            batch = remaining[:ECS_DELETE_TASK_DEFINITIONS_BATCH_SIZE]
            response = ecs_client.delete_task_definitions(taskDefinitions=batch)
            for task_definition in response.get("taskDefinitions", []):
                LOG.info(
                    "Deleted task definition %s", task_definition["taskDefinitionArn"]
                )
            for failure in response.get("failures", []):
                LOG.warning(
                    "Failed to delete task definition %s of family %s: %s (detail: %s)",
                    failure.get("arn"),
                    family,
                    failure.get("reason"),
                    failure.get("detail"),
                )
            remaining = remaining[len(batch) :]

    except ClientError as err:
        LOG.warning(
            "Failed to clean up task definitions of family %s: %s. Left behind: %s",
            family,
            err,
            ", ".join(remaining),
        )


@pytest.fixture(scope="session")
def cleanup_ecs_task_definitions(boto3_session, aws_region, keep_after):
    """Fixture to track and cleanup ECS task definitions created during tests."""
    task_families = set()

    def register_task_family(family_name):
        """Register a task family for cleanup."""
        task_families.add(family_name)

    # Provide the registration function to the test
    yield register_task_family

    # Cleanup: Deregister and delete all task definitions for tracked families
    if task_families and not keep_after:
        ecs = boto3_session.client(
            "ecs", region_name=aws_region, config=ECS_CLIENT_CONFIG
        )
        for family in sorted(task_families):
            _cleanup_ecs_task_definitions(ecs, family)
