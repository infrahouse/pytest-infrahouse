# Changelog

All notable changes to this project will be documented in this file.

## [0.27.0] - 2026-12-19

### Documentation

- Document the eks and ecs fixtures
- Add eks and ecs build and teardown times to the FAQ
- Describe the offline tests and ECSTasksNotStoppedError
- Describe the ecs fixture built on InfraHouse's ECS module

### Features

- Add the eks fixture, moved from guardduty-configuration
- Add the ecs fixture
- Run the ecs fixture's host on t3.small
- Raise ECSTasksNotStoppedError when stop_tasks() times out
- Build the ecs fixture with InfraHouse's ECS module
- Fix the ecs fixture's plan and delete its services' task definitions
- Order ECSCluster's private properties alphabetically

### Testing

- Add tests of the eks and ecs fixtures
- Let the exit-0 ECS task run before it exits
- Test the timeout of ECSCluster.stop_tasks()
- Keep the left-running ECS task alive until teardown stops it
- Test the ecs fixture built on InfraHouse's ECS module
- Test that the ecs fixture names its services' task definitions
- Test that the ecs fixture's hosts require IMDSv2

### Ci

- Python-CI.yml calls infrahouse/workflows' python-ci.yml at v1 (SEC-46 slice 6)
- Python-CD.yml calls infrahouse/workflows' python-cd.yml at v1 (SEC-46 slice 6)

## [0.26.0] - 2026-11-26

## [0.25.0] - 2026-08-14

## [0.24.1] - 2026-03-17

## [0.24.0] - 2026-01-29

### Miscellaneous Tasks

- Remove test artifact

## [0.23.1] - 2025-12-29

### Bug Fixes

- Treat cancelled ASG instance refreshes as completed state

## [0.23.0] - 2025-12-05

### Miscellaneous Tasks

- Update terraform registry.infrahouse.com/infrahouse/elasticsearch/aws to v3.12.0
- Update terraform time to ~> 0.13
- Update actions/checkout action to v6
- Update pypa/gh-action-pypi-publish digest to 3317ede
- Update dependency pytest to v9

## [0.22.0] - 2025-12-05

### Features

- Add ASG instance refresh monitoring utility with improved error handling ([#62](https://github.com/infrahouse/pytest-infrahouse/issues/62))

## [0.21.0] - 2025-11-24

### Features

- Add PostgreSQL RDS fixture with comprehensive monitoring for PMM testing ([#59](https://github.com/infrahouse/pytest-infrahouse/issues/59))

## [0.20.1] - 2025-11-20

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]
