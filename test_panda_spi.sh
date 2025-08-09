scp /home/ryley/agnos-builder/scripts/panda_test.py comma@192.168.1.157:/data/tmp/panda_test.py

ssh comma@192.168.1.157 <<EOF
sudo python3 /data/tmp/panda_test.py test-all
EOF