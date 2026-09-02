FROM python:3.13-bookworm
LABEL maintainer="Andrey Luzgin"


RUN apt-get update && \
	apt-get install -y supervisor git-all net-tools socat iputils-ping dnsutils nmap fping graphviz curl snmp python3.11 python3.11-venv  && \
	apt-get clean	&& \
	rm -rf /var/lib/apt/lists/*

# Add supervisord conf and bootstrap files.
ADD container-files /

# Application dependencies, including the NLP models, have one source of truth.
# Copy after container-files so a stale container-files/config/requirements.txt
# can never produce an image that differs from the tested application runtime.
COPY sources/requirements.txt /config/requirements.txt
COPY sources/requirements-nlp-hebrew.txt /tmp/requirements-nlp-hebrew.txt
RUN pip3 install --no-cache-dir -r /config/requirements.txt
RUN python3.11 -m venv /var/lib/nerdush/hebrew-nlp && \
    /var/lib/nerdush/hebrew-nlp/bin/pip install --no-cache-dir --upgrade pip && \
    /var/lib/nerdush/hebrew-nlp/bin/pip install --no-cache-dir -r /tmp/requirements-nlp-hebrew.txt
RUN ansible-galaxy collection install -r /config/collections.yml
EXPOSE 88
ENTRYPOINT ["/config/bootstrap.sh"]
