FROM python:3.13-bookworm
LABEL maintainer="Andrey Luzgin"


RUN apt-get update && \
	apt-get install -y supervisor git-all net-tools socat iputils-ping dnsutils nmap fping graphviz curl snmp  && \
	apt-get clean	&& \
	rm -rf /var/lib/apt/lists/*

# Add supervisord conf, bootstrap.sh files
ADD container-files /
RUN pip3 install --no-cache-dir -r /config/requirements.txt
EXPOSE 88
ENTRYPOINT ["/config/bootstrap.sh"]
