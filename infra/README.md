# Infrastructure (AWS CDK, Python)

Empty on purpose. The first stack arrives when a task needs AWS resources:

- `AuthStack` (Cognito): Task 5, after the R2 identity spike.
- Public callback endpoint: Task 2b, only if R2 shows the Consent Portal does not cover our flow.
- `AgentCoreStack` (harness execution role, hook Lambda): Task 8.
- `ApiStack` / `DataStack`: Task 15.

Every resource-creating deploy is confirmed with the project owner first.
