# Synthetic website for the application acceptance: a static site served read-only. Tests only.
ARG BASE=busybox:1.37
FROM ${BASE}
ARG SITE_VERSION=1.0.0
COPY www /www
RUN sed -i "s/SITE_VERSION/${SITE_VERSION}/" /www/index.html /www/health \
 && chmod -R a+rX,go-w /www && adduser -D -H -u 10001 site
USER 10001
EXPOSE 8080
CMD ["httpd", "-f", "-v", "-p", "8080", "-h", "/www"]
