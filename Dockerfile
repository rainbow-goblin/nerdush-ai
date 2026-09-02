FROM python:3.13-bookworm
LABEL maintainer="Andrey Luzgin"


RUN apt-get update && \
	apt-get install -y supervisor git-all net-tools socat iputils-ping dnsutils nmap fping graphviz curl snmp  && \
	apt-get clean	&& \
	rm -rf /var/lib/apt/lists/*

# Add supervisord conf and bootstrap files.
ADD container-files /

# Application dependencies, including the NLP models, have one source of truth.
# Copy after container-files so a stale container-files/config/requirements.txt
# can never produce an image that differs from the tested application runtime.
COPY sources/requirements.txt /config/requirements.txt
RUN pip3 install --no-cache-dir -r /config/requirements.txt
RUN ansible-galaxy collection install -r /config/collections.yml
EXPOSE 88
ENTRYPOINT ["/config/bootstrap.sh"]
