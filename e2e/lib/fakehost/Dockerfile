# Тестовый сервер для выкатки: Docker внутри, sshd, пользователь deploy — как машина из deploy/README.md шлюза.
FROM docker:29-dind
RUN apk add --no-cache openssh bash coreutils curl \
 && (addgroup -S docker 2>/dev/null || true) \
 && adduser -D -s /bin/bash deploy \
 && addgroup deploy docker \
 # заблокированная учётная запись (`!`) не пускает и по ключу — ставим `*`: пароля нет, ключ работает
 && sed -i 's/^deploy:!/deploy:*/' /etc/shadow \
 && sed -i 's/^#\?PasswordAuthentication.*/PasswordAuthentication no/; s/^#\?PermitRootLogin.*/PermitRootLogin no/' \
      /etc/ssh/sshd_config
COPY entrypoint.sh /usr/local/bin/fakehost-entrypoint.sh
ENTRYPOINT ["/usr/local/bin/fakehost-entrypoint.sh"]
