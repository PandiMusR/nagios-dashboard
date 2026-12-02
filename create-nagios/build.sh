#!/bin/bash

if [ $# -ne 2 ]; then
  echo "Usage: $0 <container-name> <port>"
  echo "Example: $0 nagios1 81"
  exit 1
fi

CONTAINER_NAME=$1
PORT=$2
VOLUME_PATH="/svr/${CONTAINER_NAME}"

APP_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd) || exit 1
PYTHONPATH="$APP_ROOT" python3 -B - <<'EOF' || exit 1
from services.ldap_service import read_ldap_admin_password

try:
    read_ldap_admin_password()
except RuntimeError as error:
    raise SystemExit(str(error)) from None
EOF

docker image inspect nagios-ldap:latest >/dev/null 2>&1 || exit 1

# Create volume directories
mkdir -p ${VOLUME_PATH}/etc/
mkdir -p ${VOLUME_PATH}/plugin/

# Stop and remove existing container if exists
docker stop ${CONTAINER_NAME} 2>/dev/null
docker rm ${CONTAINER_NAME} 2>/dev/null

# Run temporary container to copy files
echo "Creating temporary container to copy files..."
docker run -d --name "${CONTAINER_NAME}_temp" \
  --mount "type=bind,source=$LDAP_ADMIN_PASSWORD_FILE,target=/opt/nagios/etc/ldap-admin.password,readonly" \
  nagios-ldap:latest || exit 1
sleep 2

# Get gateway IP from temporary container
GATEWAY_IP=$(docker inspect ${CONTAINER_NAME}_temp --format='{{range .NetworkSettings.Networks}}{{.Gateway}}{{end}}')
echo "Detected gateway IP: ${GATEWAY_IP}"

# Copy files from container to host
echo "Copying Nagios files to host..."
umask 077
docker cp ${CONTAINER_NAME}_temp:/opt/nagios/etc/. ${VOLUME_PATH}/etc/ || exit 1
install -m 0600 "$LDAP_ADMIN_PASSWORD_FILE" "$VOLUME_PATH/etc/ldap-admin.password" || exit 1
docker cp ${CONTAINER_NAME}_temp:/opt/nagios/libexec/. ${VOLUME_PATH}/plugin/

# Remove temporary container
docker stop ${CONTAINER_NAME}_temp
docker rm ${CONTAINER_NAME}_temp

# Update nagios.conf with detected gateway IP
echo "Updating nagios.conf with gateway IP..."
sed -i "s|ldap://[0-9.]\+:1389|ldap://${GATEWAY_IP}:1389|g" ${VOLUME_PATH}/etc/apache2/sites-enabled/nagios.conf

# Run container with volumes and restart policy
echo "Starting Nagios container..."
docker run -d \
  --name ${CONTAINER_NAME} \
  --restart always \
  -v ${VOLUME_PATH}/etc/:/opt/nagios/etc/ \
  -v ${VOLUME_PATH}/plugin/:/opt/nagios/libexec/ \
  -p 0.0.0.0:${PORT}:80 \
  nagios-ldap:latest

# Wait for container to be ready
sleep 3
docker cp "$APP_ROOT/create-nagios/nagios.conf" "${CONTAINER_NAME}:/etc/apache2/conf.d/nagios.conf" || exit 1
docker exec ${CONTAINER_NAME} httpd -t || exit 1
docker exec ${CONTAINER_NAME} httpd -k graceful || exit 1

# Install python3 and snmp tools inside container (Alpine Linux)
echo "Installing python3 and snmp tools in container..."
docker exec ${CONTAINER_NAME} apk update
docker exec ${CONTAINER_NAME} apk add python3 py3-pip net-snmp-tools

# Restart nagios service
docker exec ${CONTAINER_NAME} /etc/init.d/nagios restart

echo "Nagios container '${CONTAINER_NAME}' started successfully!"
echo "Volume: ${VOLUME_PATH}"
echo "Access Nagios at: http://localhost:${PORT}/nagios"
