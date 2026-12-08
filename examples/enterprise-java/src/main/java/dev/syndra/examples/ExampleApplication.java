package dev.syndra.examples;

import org.springframework.boot.SpringApplication;
import org.springframework.boot.WebApplicationType;
import org.springframework.boot.autoconfigure.SpringBootApplication;
import org.springframework.context.annotation.Bean;
import org.springframework.boot.CommandLineRunner;

@SpringBootApplication
public class ExampleApplication {
    public static void main(String[] args) {
        SpringApplication runtime = new SpringApplication(ExampleApplication.class);
        runtime.setWebApplicationType(WebApplicationType.NONE);
        runtime.run(args);
    }

    @Bean
    CommandLineRunner governedCounter() {
        return args -> {
            if (args.length != 1 || !args[0].matches("[A-Za-z0-9][A-Za-z0-9._-]{0,127}")) {
                throw new IllegalArgumentException("Provide an unused counter name as the operation key");
            }
            String key = args[0];
            EnterpriseActionClient client = new EnterpriseActionClient(
                    System.getenv().getOrDefault("SYNDRA_ENTERPRISE_URL", "http://127.0.0.1:17880"),
                    requiredEnvironment("SYNDRA_ENTERPRISE_AGENT_TOKEN"));
            EnterpriseActionClient.Action intent = client.submit(new EnterpriseActionClient.Intent(
                    requiredEnvironment("SYNDRA_ENTERPRISE_AGENT_ID"), "postgres.counter.set",
                    "counter:" + key, new EnterpriseActionClient.CounterArguments(0, 42), key));
            if (!"READY".equals(intent.state())) {
                System.out.printf("Action %s state %s%n", intent.id(), intent.state());
                return;
            }
            EnterpriseActionClient.Action executed = client.execute(intent.id());
            EnterpriseActionClient.Receipt receipt = client.receipt(executed.id());
            if (!executed.id().equals(receipt.receipt().id())
                    || !"VERIFIED_SUCCESS".equals(receipt.receipt().verification_state())) {
                throw new IllegalStateException("The enterprise service did not verify the counter operation");
            }
            System.out.printf("Verified action %s, receipt %s%n", executed.id(), receipt.sha256());
        };
    }

    private static String requiredEnvironment(String name) {
        String value = System.getenv(name);
        if (value == null || value.isBlank()) {
            throw new IllegalArgumentException(name + " is required");
        }
        return value;
    }
}
