"""
Integration tests of the ``eks`` fixture: an EKS cluster with a managed node group of EC2 nodes,
in the private subnets of ``service_network``.
"""

from typing import Any, Callable, Dict, Optional

import boto3
import pytest
from botocore.client import BaseClient

# The Kubernetes version the fixture builds: the default of kubernetes_version in data/eks.
KUBERNETES_VERSION = "1.37"
CLUSTER_ADMIN_POLICY_ARN = (
    "arn:aws:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy"
)
# Values that pass every validation rule of data/eks/variables.tf.
VALID_VARIABLES = {
    "region": "us-west-2",
    "environment": "test",
    "calling_test": "test_eks.py",
    "subnet_private_ids": ["subnet-0123456789abcdef0", "subnet-0123456789abcdef1"],
}


@pytest.fixture()
def eks_client(boto3_session: boto3.Session, aws_region: str) -> BaseClient:
    """
    :return: An EKS client with the test role's credentials.
    """
    return boto3_session.client("eks", region_name=aws_region)


@pytest.fixture()
def cluster(eks: Dict[str, Any], eks_client: BaseClient) -> Dict[str, Any]:
    """
    :return: The fixture's cluster, as ``DescribeCluster`` reports it.
    """
    return eks_client.describe_cluster(name=eks["cluster_name"]["value"])["cluster"]


@pytest.fixture()
def node_group(eks: Dict[str, Any], eks_client: BaseClient) -> Dict[str, Any]:
    """
    :return: The fixture's managed node group, as ``DescribeNodegroup`` reports it.
    """
    return eks_client.describe_nodegroup(
        clusterName=eks["cluster_name"]["value"],
        nodegroupName=eks["node_group_name"]["value"],
    )["nodegroup"]


@pytest.fixture()
def cluster_creator_arn(
    boto3_session: boto3.Session, test_role_arn: Optional[str], aws_region: str
) -> str:
    """
    The IAM principal that created the cluster: the role Terraform assumed, ``--test-role-arn``,
    or else the caller's own principal.

    :return: The principal's IAM ARN, as an EKS access entry names it.
    """
    if test_role_arn:
        return test_role_arn
    caller_arn = boto3_session.client(
        "sts", region_name=aws_region
    ).get_caller_identity()["Arn"]
    if ":assumed-role/" not in caller_arn:
        return caller_arn
    # arn:aws:sts::<account>:assumed-role/<role name>/<session>: IAM knows the role's full ARN.
    role_name = caller_arn.split("/")[1]
    return boto3_session.client("iam").get_role(RoleName=role_name)["Role"]["Arn"]


def test_cluster_is_active(eks: Dict[str, Any], cluster: Dict[str, Any]) -> None:
    """
    The cluster is ACTIVE, at the Kubernetes version the fixture pins.
    """
    assert cluster["status"] == "ACTIVE"
    assert cluster["version"] == KUBERNETES_VERSION
    assert eks["kubernetes_version"]["value"] == KUBERNETES_VERSION


def test_cluster_network_and_access(
    cluster: Dict[str, Any], service_network: Dict[str, Any]
) -> None:
    """
    The cluster is in the private subnets of ``service_network``, its API endpoint is both
    public and private, and it authenticates through access entries only.
    """
    vpc_config = cluster["resourcesVpcConfig"]
    assert sorted(vpc_config["subnetIds"]) == sorted(
        service_network["subnet_private_ids"]["value"]
    )
    assert vpc_config["vpcId"] == service_network["vpc_id"]["value"]
    assert vpc_config["endpointPublicAccess"] is True
    assert vpc_config["endpointPrivateAccess"] is True
    assert cluster["accessConfig"]["authenticationMode"] == "API"


def test_node_group_is_active(
    eks: Dict[str, Any],
    node_group: Dict[str, Any],
    autoscaling_client: BaseClient,
) -> None:
    """
    The node group is ACTIVE with no health issue, and has ``node_count`` nodes, all in service.
    """
    node_count = eks["node_count"]["value"]
    assert node_group["status"] == "ACTIVE"
    assert node_group["health"]["issues"] == []
    assert node_group["version"] == KUBERNETES_VERSION
    assert node_group["capacityType"] == "ON_DEMAND"
    assert node_group["scalingConfig"] == {
        "minSize": node_count,
        "maxSize": node_count,
        "desiredSize": node_count,
    }

    group_names = [
        group["name"] for group in node_group["resources"]["autoScalingGroups"]
    ]
    groups = autoscaling_client.describe_auto_scaling_groups(
        AutoScalingGroupNames=group_names
    )["AutoScalingGroups"]
    nodes = [instance for group in groups for instance in group["Instances"]]
    assert len(nodes) == node_count, nodes
    for node in nodes:
        assert node["LifecycleState"] == "InService", node
        assert node["HealthStatus"] == "Healthy", node


def test_cluster_creator_administers_cluster(
    eks: Dict[str, Any], eks_client: BaseClient, cluster_creator_arn: str
) -> None:
    """
    The principal that created the cluster has an access entry with the cluster admin policy,
    scoped to the whole cluster.
    """
    cluster_name = eks["cluster_name"]["value"]
    principals = [
        arn
        for page in eks_client.get_paginator("list_access_entries").paginate(
            clusterName=cluster_name
        )
        for arn in page["accessEntries"]
    ]
    assert cluster_creator_arn in principals

    policies = eks_client.list_associated_access_policies(
        clusterName=cluster_name, principalArn=cluster_creator_arn
    )["associatedAccessPolicies"]
    assert {
        policy["policyArn"]: policy["accessScope"]["type"] for policy in policies
    } == {CLUSTER_ADMIN_POLICY_ARN: "cluster"}


def test_outputs_match_eks(
    eks: Dict[str, Any], cluster: Dict[str, Any], node_group: Dict[str, Any]
) -> None:
    """
    Every output of the fixture agrees with what EKS's API reports.
    """
    assert eks["cluster_name"]["value"] == cluster["name"]
    assert eks["cluster_arn"]["value"] == cluster["arn"]
    assert eks["cluster_endpoint"]["value"] == cluster["endpoint"]
    assert (
        eks["cluster_certificate_authority_data"]["value"]
        == cluster["certificateAuthority"]["data"]
    )
    assert eks["kubernetes_version"]["value"] == cluster["version"]
    assert eks["platform_version"]["value"] == cluster["platformVersion"]
    assert eks["node_group_name"]["value"] == node_group["nodegroupName"]
    assert eks["node_role_arn"]["value"] == node_group["nodeRole"]
    assert node_group["instanceTypes"] == [eks["node_instance_type"]["value"]]
    assert eks["node_count"]["value"] == node_group["scalingConfig"]["desiredSize"]


def test_valid_variables_pass(variables_plan: Callable) -> None:
    """
    Values within the module's rules pass its validation: the rules don't reject good input.
    """
    process = variables_plan("eks").plan(VALID_VARIABLES)
    assert process.returncode == 0, process.stderr


@pytest.mark.parametrize(
    "name, value, message",
    [
        ("node_count", 0, "node_count must be between 1 and 10. Got: 0"),
        ("node_count", 11, "node_count must be between 1 and 10. Got: 11"),
        (
            "kubernetes_version",
            "1.37.0",
            "kubernetes_version must be a minor version such as 1.37. Got: 1.37.0",
        ),
        (
            "subnet_private_ids",
            ["subnet-0123456789abcdef0"],
            "EKS needs subnets in 2 or more availability zones. Got 1 subnets.",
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
    plan = variables_plan("eks")
    process = plan.plan({**VALID_VARIABLES, name: value})
    assert process.returncode != 0
    assert message in plan.message(process), process.stderr
