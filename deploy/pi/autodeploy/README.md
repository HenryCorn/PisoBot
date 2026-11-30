# Auto-deploy CI gate (incomplete)

This directory currently contains only a **read-only CI gate**, not an
auto-deployer. Do not install a timer or use this script to authorize a
production deployment. It resolves a public branch and checks for a successful
`Tests` push workflow and `unittest` job for that exact SHA. API errors,
rate limits, missing jobs and branch changes fail closed.

Run `python3 deploy/pi/autodeploy/ci_gate.py HenryCorn/PisoBot` to inspect the
gate. Exit 0 means only that CI passed: it does not establish approval,
ancestry, deployment safety, or state compatibility.

The timer, release preparation, backup, migration, health check, alerting,
rollback and power-loss recovery are not implemented.
