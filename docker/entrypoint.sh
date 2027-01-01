#!/bin/bash
set -e

echo "=================================================="
echo "Goodreads → StoryGraph Sync Service"
echo "=================================================="

# Set timezone
if [ -n "$TZ" ]; then
    echo "Setting timezone to: $TZ"
    export TZ
else
    echo "Using default timezone: America/New_York"
    export TZ=America/New_York
fi

# Validate required environment variables, unless the accounts are in a file
if [ ! -f /data/config/accounts.json ]; then
    if [ -z "$GOODREADS_EMAIL" ] || [ -z "$GOODREADS_PASSWORD" ]; then
        echo "ERROR: GOODREADS_EMAIL and GOODREADS_PASSWORD must be set"
        exit 1
    fi

    if [ -z "$STORYGRAPH_EMAIL" ] || [ -z "$STORYGRAPH_PASSWORD" ]; then
        echo "ERROR: STORYGRAPH_EMAIL and STORYGRAPH_PASSWORD must be set"
        exit 1
    fi
fi

# Validate /data mount
if [ ! -d "/data" ]; then
    echo "ERROR: /data volume is not mounted"
    exit 1
fi

# Ensure directory structure exists
mkdir -p /data/logs/runs \
    /data/artifacts/screenshots \
    /data/artifacts/html \
    /data/state

# Set default cron schedule if not provided
CRON_SCHEDULE="${CRON_SCHEDULE:-0 3 * * *}"

echo "Configuring cron schedule: $CRON_SCHEDULE"

# Create crontab from template
sed "s|{{CRON_SCHEDULE}}|$CRON_SCHEDULE|g" /app/crontab.template > /tmp/crontab.txt

# Install crontab for current user
crontab /tmp/crontab.txt

# Save the environment for scheduled syncs. It holds passwords, so keep it private.
(umask 077 && export -p > "$HOME/sync-env.sh")

echo "Crontab installed successfully:"
crontab -l

echo "=================================================="
echo "Service initialization complete"
echo "Logs will be written to: /data/logs/"
echo "Next scheduled run: $(date -d "$(echo $CRON_SCHEDULE | awk '{print $2":"$1}')" '+%Y-%m-%d %H:%M' 2>/dev/null || echo 'See crontab schedule')"
echo "=================================================="

# Start a virtual screen for the browser window, which every sync shares
echo "Starting virtual screen $DISPLAY"
rm -f "/tmp/.X${DISPLAY#:}-lock"  # Left behind when the container restarts
Xvfb "$DISPLAY" -screen 0 1280x1024x24 -nolisten tcp &
for _ in {1..20}; do
    [ -e "/tmp/.X11-unix/X${DISPLAY#:}" ] && break
    sleep 0.25
done

# Run initial sync if INITIAL_SYNC is set
if [ "$INITIAL_SYNC" = "true" ]; then
    echo "Running initial sync..."
    /app/sync_wrapper.sh || echo "Initial sync failed. It will be tried again on schedule."
fi

# Start cron in foreground
echo "Starting cron daemon..."
exec cron -f
