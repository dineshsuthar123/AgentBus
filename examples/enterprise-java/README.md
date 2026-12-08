# Spring Boot governed action example

This command-line Spring Boot app uses the same enterprise API as the Python and TypeScript clients. It submits an action through policy, uses the platform-owned counter execution channel when authorized, and retrieves the service-generated outcome receipt. It does not start a web listener.

Build with Java 21 and Maven 3.9.

```powershell
mvn -f examples/enterprise-java/pom.xml package
```

Start the [developer preview](../../docs/enterprise/README.md). Register an agent with the `postgres.counter.set` capability and issue its scoped agent token. Configure `SYNDRA_ENTERPRISE_AGENT_ID` and `SYNDRA_ENTERPRISE_AGENT_TOKEN` in the process environment. The app defaults to the local Compose service. Set `SYNDRA_ENTERPRISE_URL` for another trusted origin. Publish a policy for the exact counter resource. Run with a new disposable counter name.

```powershell
java -jar examples/enterprise-java/target/enterprise-actions-0.1.0.jar java-preview-1
```

A pending policy approval prints the persisted action ID. After review, rerun the exact same command with the same operation key. The service independently observes the current application state before it records a verified outcome.
