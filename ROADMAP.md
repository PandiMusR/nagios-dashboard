# Project roadmap

This file holds the only active list of frozen work. Everything else is governed by
[POLICY.md](POLICY.md).

| Status | Work |
| --- | --- |
| Completed | Shared Nagios config locking, guarded publication, Adaptive Native Topology, Navigation Visibility, collector reliability, Monitoring API v2 and pagination, batch stage reconciliation, alarm synchronization, structured logging, administrator operational health, Stage History event-source filtering (schema 11), and M.2C (private LDAP administrator credential and Waitress 3.0.2, sequences 1 and 2). |
| Active | Review the [manifest-cohort publisher proposal](docs/proposals/publisher-manifest-cohorts.md). It removes the per-release publisher code change and is a Level 3 change. |
| Frozen | Native Topology v1.2, the security track (SEC.1–SEC.3, SEC.2B, DNS/TLS, network boundary and legacy proxy changes), and Intensive Monitoring. Resume only when the owner names the track. Keep the branches and evidence. |
| Pending | Track installed unit sources and modes in release manifests. A complete isolated recovery exercise of the stage DB, Nagios volumes, LDAP, credentials and publisher state. A consistent SQLite backup in `full_backup.sh`. |

The security backlog covers proxy authentication and session isolation, ingress and TLS
boundaries, legacy access paths and credential defaults, backup download path sanitization,
and public `/health` exposure. These items are Level 3.

The maintenance backlog covers duplicated JSON and host-definition helpers, declarative runtime
inventories, stage-history writes that commit separately from SQLite stage updates, and log
retention for the collector and audit logs.
