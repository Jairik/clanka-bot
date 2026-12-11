# syntax=docker/dockerfile:1
# Thin local wrapper over the digest-pinned Hermes Agent release. The wrapper
# exists for the clanka/core:<content-key> tag and first-boot seeding, not to
# fork the runtime: config, SOUL and skills are copied read-only and the
# entrypoint hands off to the image's own stage2 bootstrap and command wrapper.
#
# Pin the common multiarch index, never a platform manifest, so the same
# Compose file resolves to amd64 on the dev box and arm64 on the Pi.
#
# v1.0.0 index: sha256:0e964bd756f03328d591d12e5457259fdc494f014defc800dfe36798f9d392a8
# v1.0.0 arm64: sha256:1aaef3c5926e34f102f045f3c85e8831fab3fafd7cd6efdb7016467beeb34411
# v1.0.0 amd64: sha256:f990faa486dcc365a8ac2e7751059926aab05c20780c3d13c802895a913a0eb7
ARG HERMES_IMAGE=nousresearch/hermes-agent:v1.0.0@sha256:0e964bd756f03328d591d12e5457259fdc494f014defc800dfe36798f9d392a8
FROM ${HERMES_IMAGE}

# The image's hermes user is uid/gid 10000. Pre-create the workspace mount
# point with that ownership so a fresh named volume inherits it on first use.
USER root
RUN mkdir -p /workspace && chown 10000:10000 /workspace

COPY config.yaml /opt/clanka/config.yaml
COPY speaker-mcp.yaml /opt/clanka/speaker-mcp.yaml
COPY SOUL.md /opt/clanka/SOUL.md
COPY skills/ /opt/clanka/skills/
COPY plugins/ /opt/clanka/plugins/
COPY provision.py /opt/clanka/provision.py
COPY entrypoint.sh /opt/clanka/entrypoint.sh
RUN chmod 0755 /opt/clanka/entrypoint.sh /opt/clanka/provision.py

# Run unprivileged with cap_drop ALL (see docker-compose.yml). The entrypoint
# invokes the image's documented non-PID-1 bootstrap: stage2 seeds a fresh home
# and migrates config, then the stock main-wrapper starts one gateway.
USER 10000:10000
ENTRYPOINT ["/opt/clanka/entrypoint.sh"]
CMD ["gateway", "run", "--no-supervise"]
