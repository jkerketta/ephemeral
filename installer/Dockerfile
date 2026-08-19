# Placeholder Dockerfile for installer (Phase 5)
FROM alpine:3.19
RUN apk add --no-cache bash curl
COPY install.sh /usr/local/bin/install.sh
RUN chmod +x /usr/local/bin/install.sh
CMD ["install.sh"]
