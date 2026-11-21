{{- define "syndra.studioNginx" -}}
pid /tmp/nginx.pid;
error_log /dev/stderr warn;
events { worker_connections 512; }
http {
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
    location ~ ^/(v1/|scim/v2/|mcp(?:/|$)|[.]well-known/oauth-protected-resource/v1/mcp/|docs$|openapi[.]json$) {
      proxy_pass http://{{ include "syndra.name" . }}-api:8080;
      proxy_http_version 1.1;
      proxy_set_header Connection "";
      proxy_buffering off;
      proxy_read_timeout 65s;
    }
    location / { return 404; }
  }
}
{{- end -}}
