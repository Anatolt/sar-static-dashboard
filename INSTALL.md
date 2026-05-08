# Installation

This example assumes Debian or Ubuntu and nginx, but the generated dashboard is
plain static HTML and can be served by any web server.

## 1. Enable sysstat on every host

```sh
apt-get update
apt-get install -y sysstat
systemctl enable --now sysstat-collect.timer sysstat-summary.timer
```

## 2. Install the dashboard generator

```sh
install -d /opt/sar-static-dashboard /etc/sar-static-dashboard /var/www/sysstat-dashboard
cp -a bin README.md LICENSE config.example.json /opt/sar-static-dashboard/
cp config.example.json /etc/sar-static-dashboard/config.json
```

Edit `/etc/sar-static-dashboard/config.json` and list the hosts. Use `"ssh": null`
for the local host and an SSH host alias for remote hosts.

## 3. Generate once

```sh
/opt/sar-static-dashboard/bin/sar_static_dashboard.py \
  --config /etc/sar-static-dashboard/config.json \
  --output /var/www/sysstat-dashboard
```

## 4. Run periodically with systemd

```sh
cp systemd/sar-static-dashboard.service /etc/systemd/system/
cp systemd/sar-static-dashboard.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now sar-static-dashboard.timer
```

## 5. Serve with nginx

```nginx
location /sysstat/ {
    alias /var/www/sysstat-dashboard/;
    index index.html;
    try_files $uri $uri/ =404;
}
```

Protect this location with HTTP auth, a VPN, or an IP allowlist unless the data
is intentionally public.
