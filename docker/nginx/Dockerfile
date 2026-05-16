FROM nginx:1.27-alpine

# Copy config
COPY nginx.conf /etc/nginx/nginx.conf

# Create cert directory
RUN mkdir -p /etc/nginx/certs

# Health check
HEALTHCHECK --interval=10s --timeout=3s --retries=3 \
  CMD wget -q --spider http://localhost/health || exit 1

EXPOSE 80 443

CMD ["nginx", "-g", "daemon off;"]
