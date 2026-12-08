#define _GNU_SOURCE
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/syscall.h>
#include <sys/un.h>
#include <unistd.h>

#define RENDEZVOUS "NCD044_EXEC_SOCKET"

int main(int argc, char **argv)
{
    (void)argv;
    if (argc != 1)
        return 2;
    const char *rendezvous = getenv(RENDEZVOUS);
    if (rendezvous == NULL || strcmp(rendezvous, FIXED_SOCKET) != 0)
        return 2;

    struct sockaddr_un address = { .sun_family = AF_UNIX, .sun_path = FIXED_SOCKET };
    int connection = socket(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC, 0);
    if (connection == -1 || connect(connection, (struct sockaddr *)&address, sizeof(address)) == -1) {
        perror("bootstrap rendezvous");
        return 3;
    }
    int pidfd = (int)syscall(SYS_pidfd_open, getpid(), 0);
    if (pidfd == -1) {
        perror("bootstrap self pidfd");
        return 4;
    }

    char marker = 'P';
    struct iovec data = { .iov_base = &marker, .iov_len = 1 };
    union {
        struct cmsghdr align;
        char bytes[CMSG_SPACE(sizeof(pidfd))];
    } control = { 0 };
    struct msghdr message = {
        .msg_iov = &data, .msg_iovlen = 1,
        .msg_control = control.bytes, .msg_controllen = sizeof(control.bytes),
    };
    struct cmsghdr *header = CMSG_FIRSTHDR(&message);
    header->cmsg_level = SOL_SOCKET;
    header->cmsg_type = SCM_RIGHTS;
    header->cmsg_len = CMSG_LEN(sizeof(pidfd));
    memcpy(CMSG_DATA(header), &pidfd, sizeof(pidfd));
    if (sendmsg(connection, &message, MSG_NOSIGNAL) != 1) {
        perror("bootstrap sendmsg");
        return 5;
    }

    struct pollfd ack = { .fd = connection, .events = POLLIN };
    if (poll(&ack, 1, 1000) != 1 || !(ack.revents & POLLIN) ||
            recv(connection, &marker, 1, MSG_TRUNC) != 1 || marker != 'A') {
        fputs("bootstrap acknowledgement failed\n", stderr);
        return 6;
    }
    close(pidfd);
    close(connection);
    if (unsetenv(RENDEZVOUS) == -1) {
        perror("bootstrap unsetenv");
        return 7;
    }
    char *const fixture[] = { FIXED_DOTNET, "exec", "--fx-version", FIXED_RUNTIME,
                             FIXED_FIXTURE, FIXED_ARG_A, FIXED_ARG_B, NULL };
    execv(FIXED_DOTNET, fixture);
    perror("bootstrap exec");
    return 8;
}
