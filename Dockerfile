FROM python:3.13-bookworm
LABEL maintainer="Andrey Luzgin"

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        supervisor git openssh-client net-tools socat iputils-ping dnsutils \
        nmap fping graphviz curl snmp ca-certificates traceroute && \
    rm -rf /var/lib/apt/lists/*

# The image contains the runtime and dependencies only. Application source,
# config.yml, Stanza models and compiled NLP data are mounted from /opt/nerdush.
COPY container-files /
COPY requirements-v2.txt requirements-v2-graph.txt requirements-v2-network.txt \
     requirements-v2-nlp.txt requirements-v2-runtime.txt /config/
RUN python3 -m pip install --no-cache-dir -r /config/requirements-v2-runtime.txt && \
    python3 -m pip check
RUN ansible-galaxy collection install -r /config/collections.yml

EXPOSE 88
ENTRYPOINT ["/config/bootstrap.sh"]

