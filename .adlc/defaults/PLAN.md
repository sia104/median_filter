# Maintenance plan

Read by the `asf-maintain` skill before every scheduled run (specification §6.4).

## Jobs

| Job | Schedule | Notes |
| --- | --- | --- |
| Dependency and CVE watch | nightly | open one Build run per fixable advisory |
| `asf audit` | nightly | report any gap to the human immediately |
| Recurring lessons | weekly | `asf lesson recurring --propose --open-pr` |
| Entropy and doc gardening | weekly | at most 2 small Build runs per week |

## Out of bounds

- Major-version upgrades: propose only; the human decides.
- Anything that touches auth, payments, data migrations or releases.
