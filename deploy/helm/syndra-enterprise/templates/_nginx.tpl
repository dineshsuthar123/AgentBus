{{- define "syndra.studioNginx" -}}
pid /tmp/nginx.pid;
error_log /dev/stderr warn;
events { worker_connections 2048; }
http {
  map "$request_method:$uri" $syndra_control_request {
      default 0;
      ~^(?:GET:/(?:healthz|readyz)|PUT:/v1/security/lockdown|POST:/v1/policies)$ 1;
      ~^DELETE:/v1/(?:agents/[^/]+/(?:credentials/[^/]+|workload-identity)|members/[^/]+)$ 1;
      ~^POST:/v1/(?:actions/[^/]+/(?:cancel|complete|reconcile)|models/requests/[^/]+/(?:cancel|reconcile)|policies/[^/]+/restore|runtime/(?:workflow-runs/[^/]+/control/(?:cancel|pause)|jobs/[^/]+/cancel))$ 1;
  }
  map $syndra_control_request $syndra_execution_key { 0 $server_addr; 1 ""; }
  map $syndra_control_request $syndra_control_key { 0 ""; 1 $server_addr; }
  limit_conn_zone $syndra_execution_key zone=enterprise_backend:1m;
  limit_conn_zone $syndra_control_key zone=enterprise_control:1m;
  include /etc/nginx/mime.types;
  default_type application/octet-stream;
  client_body_temp_path /tmp/client-body;
  proxy_temp_path /tmp/proxy;
  fastcgi_temp_path /tmp/fastcgi;
  uwsgi_temp_path /tmp/uwsgi;
  scgi_temp_path /tmp/scgi;
  access_log off;
  server_tokens off;
  server {
    listen 8081;
    root /usr/share/nginx/html;
    client_max_body_size 1m;
    add_header X-Content-Type-Options nosniff always;
    add_header Referrer-Policy no-referrer always;
    add_header X-Frame-Options DENY always;
    location = / { return 302 /enterprise/; }
    location = /enterprise { return 308 /enterprise/; }
    location /enterprise/ {
        add_header Content-Security-Policy "default-src 'self'; script-src 'self'; style-src 'self'; font-src 'self'; img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'" always;
        add_header X-Content-Type-Options nosniff always;
        add_header Referrer-Policy no-referrer always;
        add_header X-Frame-Options DENY always;
        add_header Cache-Control no-store always;
        try_files $uri $uri/ /enterprise/index.html;
    }
    location ~ ^/(v1/|scim/v2/|mcp(?:/|$)|[.]well-known/(?:agent-card[.]json$|oauth-protected-resource/v1/mcp/)|docs$|openapi[.]json$) {
      limit_conn enterprise_backend 120;
      limit_conn enterprise_control 8;
      limit_conn_status 429;
      error_page 429 = @enterprise_overloaded;
      proxy_pass http://{{ include "syndra.name" . }}-api:8080;
      proxy_http_version 1.1;
      proxy_set_header Connection "";
      proxy_buffering off;
      proxy_read_timeout 65s;
    }
    location @enterprise_overloaded {
        default_type application/json;
        add_header Retry-After 1 always;
        add_header Cache-Control no-store always;
        return 429 '{"jsonrpc":"2.0","id":null,"error":{"code":1004,"message":"Enterprise ingress is at capacity"},"detail":"Enterprise ingress is at capacity"}';
    }
    location / { return 404; }
  }
}
{{- end -}}
