FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends openssh-server nginx \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --shell /bin/sh shipgate \
    && passwd -d shipgate \
    && install -d -o shipgate -g shipgate /srv/shipgate
COPY nginx.conf /etc/nginx/nginx.conf
COPY start.sh /usr/local/bin/start-shipgate
EXPOSE 22 8080
ENTRYPOINT ["/bin/sh", "/usr/local/bin/start-shipgate"]
