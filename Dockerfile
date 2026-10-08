FROM python:3.13-bookworm
LABEL maintainer="Andrey Luzgin"

RUN apt-get update && \
	apt-get install -y supervisor git-all net-tools socat iputils-ping dnsutils nmap fping graphviz curl snmp  && \
	apt-get clean	&& \
	rm -rf /var/lib/apt/lists/*

# Add supervisord conf and bootstrap files.
ADD container-files /

# Application dependencies, including the NLP models.
COPY sources/requirements.txt /config/requirements.txt
RUN pip3 install --no-cache-dir -r /config/requirements.txt
ENV STANZA_RESOURCES_DIR=/usr/local/share/stanza_resources
RUN python3 -c "import stanza; stanza.download('he', model_dir='/usr/local/share/stanza_resources', package='default', processors='tokenize,mwt,pos,lemma,depparse', verbose=False)"
COPY sources/YAML/container-files/config/collections.yml /config/collections.yml
RUN ansible-galaxy collection install -r /config/collections.yml
EXPOSE 88
ENTRYPOINT ["/config/bootstrap.sh"]
