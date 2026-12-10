# Requirements: Release Console

## Introduction

The mock Jira board currently hosts review, deploy and configuration actions. Real Jira cannot. This spec moves those actions into an Appian "Release Console" and keeps Jira (mock now, real later) as the source of tickets and webhooks. Context, decisions and working rules are in `.kiro/steering/release-console.md`.

## Requirements

### Requirement 1: Branch isolation
**User story:** As the repo owner, I want this work kept off `main`, so that the current implementation stays as it is.

1. WHEN work starts THEN all changes SHALL be made on `feature/release-console`.
2. WHEN this branch is used THEN `main` and the original `mock_jira_app.py` SHALL be unchanged and still runnable.

### Requirement 2: Secure, reachable orchestrator
**User story:** As an operator, I want the orchestrator reachable from Appian but protected, so that nobody else can package or deploy.

1. WHEN any request to any route has a missing or wrong `X-Webhook-Token` THEN the orchestrator SHALL answer 401.
2. IF `PUBLIC_MODE` is true and no token is set THEN the orchestrator SHALL refuse to start.
3. WHEN the tunnel is running THEN Appian SHALL reach the orchestrator over public HTTPS using the token.

### Requirement 3: Managed configuration
**User story:** As an administrator, I want to manage the Jira-to-Appian user mapping and the target environments from the console, so that I do not edit files.

1. WHEN an administrator saves the user mapping THEN the orchestrator SHALL apply it to new runs without a restart.
2. WHEN an administrator adds or edits a target environment (name, domain, API key, API version) THEN the orchestrator SHALL persist it and restart only the Deployment MCP with the new environment.
3. API keys SHALL be write-only: no response, UI field, log line or commit SHALL contain a stored key.
4. IF a deploy is running THEN configuration changes that restart the Deployment MCP SHALL be refused.
5. The source environment and the default target environment SHALL NOT be deletable.

### Requirement 4: Runs visibility
**User story:** As a release manager, I want to see every run and its detail in Appian, so that I know what was picked and why.

1. WHEN the Runs page opens THEN it SHALL list runs with state, ticket, package and deploy state, and refresh automatically.
2. WHEN a run is opened THEN the detail SHALL show steps and objects by tier (auto, review, left out) with reasons and flags.
3. Each console read response SHALL stay under 30 KB.

### Requirement 5: Review
**User story:** As a reviewer, I want to include or exclude objects in review, so that the package is right.

1. WHEN a run is in `needs_review` THEN the reviewer SHALL be able to include or exclude objects and continue; the reviewer recorded SHALL be the logged-in Appian user.
2. IF the decision would leave the package empty THEN the console SHALL block it.
3. WHEN the reviewer abandons the run THEN the run SHALL become `held` with nothing created or claimed.

### Requirement 6: Deploy and ledger actions
**User story:** As a release manager, I want to deploy and manage the ledger from Appian.

1. WHEN a packaged run is deployed THEN the console SHALL let the user pick a target environment from the orchestrator's list.
2. IF a deploy is withheld for drift THEN the console SHALL list the changed objects with checkboxes and offer "Deploy anyway" sending `accept_drift`.
3. The console SHALL offer Mark shipped and Release claims, each after a confirmation.
4. WHEN the baseline is reset THEN the orchestrator SHALL store it in the ledger for the given app and environment.

### Requirement 7: Jira-like mock board
**User story:** As a developer, I want the mock board to behave like Jira, so that I can test the real flow.

1. The new board SHALL look like Jira (header, project sidebar, board, issue cards, issue view, create dialog).
2. WHEN an issue changes status THEN the board SHALL send the existing webhook without waiting for the run.
3. The board SHALL link each issue to the Release Console and SHALL NOT offer package or deploy actions.

### Requirement 8: Extensible boards
**User story:** As a maintainer, I want to add boards without touching the picker.

1. WHEN a provider webhook arrives at `POST /webhook/{provider}` THEN an adapter SHALL convert it to the internal ticket event.
2. Adding a board SHALL need only a new adapter file.

### Requirement 9: Operations
1. The README SHALL describe tunnel, token, console, configuration and branch switching.
2. Verification SHALL use compile checks and small smoke checks; the full test suite SHALL NOT be run unless the user asks.
3. Secrets SHALL NOT be printed or committed.
