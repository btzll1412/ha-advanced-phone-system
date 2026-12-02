ARG BUILD_FROM
FROM $BUILD_FROM

# Install system dependencies
RUN apk add --no-cache \
    python3 \
    py3-pip \
    asterisk \
    asterisk-sample-config \
    asterisk-sounds-en \
    curl \
    wget \
    bash \
    espeak \
    sox \
    ffmpeg \
    fail2ban \
    iptables \
    ip6tables \
    tzdata \
    && rm -rf /var/cache/apk/*

# Install Python packages
RUN pip3 install --no-cache-dir \
    fastapi \
    uvicorn \
    aiofiles \
    pydantic \
    python-multipart \
    requests \
    gtts

# Create necessary directories
RUN mkdir -p /data/database \
    && mkdir -p /data/recordings \
    && mkdir -p /var/lib/asterisk/sounds/custom \
    && mkdir -p /var/lib/asterisk/sounds/ivr \
    && mkdir -p /var/lib/asterisk/agi-bin \
    && mkdir -p /var/spool/asterisk/outgoing \
    && mkdir -p /var/spool/asterisk/tmp \
    && chown -R asterisk:asterisk /var/lib/asterisk \
    && chown -R asterisk:asterisk /var/spool/asterisk

# Copy application files
COPY rootfs /

# Set execute permissions
RUN chmod +x /etc/services.d/phone-system/run \
    && chmod +x /etc/cont-init.d/*.sh \
    && chmod +x /var/lib/asterisk/agi-bin/*.py 2>/dev/null || true

# Expose ports
EXPOSE 5060/tcp 5060/udp 8088/tcp

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD curl -f http://localhost:8088/health || exit 1

# Labels


# Make startup scripts executable
RUN chmod +x /etc/cont-init.d/*.sh
LABEL io.hass.version="1.2.0" \
      io.hass.type="addon" \
      io.hass.arch="armhf|armv7|aarch64|amd64|i386"
