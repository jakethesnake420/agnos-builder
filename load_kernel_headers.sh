#!/usr/bin/env bash
scp output/linux-headers*.deb comma@192.168.1.174:/tmp/
ssh comma@192.168.1.174 "sudo apt install -yq /tmp/linux-headers*.deb"

