upstream api_upstream {
    server api:8000;
    keepalive 64;
}
