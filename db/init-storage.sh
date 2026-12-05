#!/bin/sh
set -eu
umask 077
if [ ! -s /certs/public.crt ] || [ ! -s /certs/private.key ]; then
    openssl req -x509 -newkey rsa:3072 -nodes -days 825 -subj /CN=storage \
        -addext subjectAltName=DNS:storage -keyout /certs/private.key -out /certs/public.crt
fi
cp /certs/public.crt /client/ca.pem
if [ ! -s /client/password ]; then
    openssl rand -hex 32 > /client/password
fi
