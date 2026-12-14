# hermes-keeper

Autonomous 24/7 lifecycle watchdog for the Hermes InstaBox VM.
Runs cleanly on Hostless Free tier (`python:3.12-slim`, ~20 MiB RAM), keeping the InstaBox machine healthy and recycling it before the 120-minute run cap without interrupting in-flight turns.
Deployed via Hostless autoDeployOnPush.
