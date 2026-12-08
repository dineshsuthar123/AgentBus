package dev.syndra.examples;

import java.net.InetSocketAddress;
import java.net.ProxySelector;
import java.net.URI;
import java.net.http.HttpClient;
import java.time.Duration;

import org.springframework.http.client.JdkClientHttpRequestFactory;
import org.springframework.web.client.RestClient;

public final class EnterpriseActionClient {
    public record CounterArguments(long expected_revision, long value) {}
    public record Intent(String agent_id, String operation, String resource,
                         CounterArguments arguments, String idempotency_key) {}
    public record Action(String id, String state, String verification_state) {}
    public record Receipt(ReceiptContent receipt, String sha256, String integrity) {}
    public record ReceiptContent(String id, String verification_state) {}

    private final RestClient http;

    public EnterpriseActionClient(String baseUrl, String token) {
        URI endpoint = URI.create(baseUrl);
        boolean loopback = "127.0.0.1".equals(endpoint.getHost()) || "[::1]".equals(endpoint.getHost());
        if (endpoint.getHost() == null || endpoint.getUserInfo() != null || endpoint.getQuery() != null
                || endpoint.getFragment() != null || !(endpoint.getPath().isEmpty() || endpoint.getPath().equals("/"))
                || !("https".equals(endpoint.getScheme()) || (loopback && "http".equals(endpoint.getScheme())))) {
            throw new IllegalArgumentException("Use an HTTPS origin or a numeric loopback preview origin");
        }
        HttpClient transport = HttpClient.newBuilder().followRedirects(HttpClient.Redirect.NEVER)
                .proxy(ProxySelector.of((InetSocketAddress) null)).connectTimeout(Duration.ofSeconds(4)).build();
        JdkClientHttpRequestFactory requests = new JdkClientHttpRequestFactory(transport);
        requests.setReadTimeout(Duration.ofSeconds(10));
        http = RestClient.builder().baseUrl(baseUrl).requestFactory(requests)
                .defaultHeaders(headers -> headers.setBearerAuth(token)).build();
    }

    public Action submit(Intent intent) {
        return http.post().uri("/v1/actions/submit").body(intent).retrieve().requiredBody(Action.class);
    }

    public Action execute(String actionId) {
        return http.post().uri("/v1/actions/{id}/execute", actionId).retrieve().requiredBody(Action.class);
    }

    public Receipt receipt(String actionId) {
        return http.get().uri("/v1/actions/{id}/receipt", actionId).retrieve().requiredBody(Receipt.class);
    }
}
