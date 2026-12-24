FROM quay.io/frrouting/frr:10.7.1

# FRR sidecar image for garuda-tunnel annotation-layer model.
# Configuration is rendered at container startup by garuda-frr-entrypoint from:
#   - Profile ConfigMap mount at /etc/garuda/profile/ (frr.conf.tmpl, daemons)
#   - Intent annotations via Downward API at /etc/garuda/intent/annotations
#   - Env vars injected by MAP (OSPF_INTERFACES, REDISTRIBUTE, OSPF_ROUTER_ID,
#     PROFILE, PBR_TRANSIT_TAG, PBR_TRANSIT_INTERFACES).

# Install Python and pip, then install garuda-frr as a proper package.
# --break-system-packages: this image has no virtualenv; the container IS the
# isolation boundary. We install into the system Python intentionally.
RUN apk add --no-cache python3 py3-pip

COPY src /opt/garuda-frr/src
COPY pyproject.toml /opt/garuda-frr/pyproject.toml
RUN pip3 install --no-cache-dir --break-system-packages /opt/garuda-frr/

# watchfrr restart hook: fail fast when an FRR daemon dies instead of an in-place restart.
COPY watchfrr-restart.sh /usr/local/bin/garuda-watchfrr-restart
RUN chmod 755 /usr/local/bin/garuda-watchfrr-restart

ENTRYPOINT ["garuda-frr-entrypoint"]
