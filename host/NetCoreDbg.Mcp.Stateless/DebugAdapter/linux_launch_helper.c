#define _GNU_SOURCE
#include <errno.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/time.h>
#include <sys/un.h>
#include <sys/xattr.h>
#include <unistd.h>

extern char **environ;

static int send_pin(int connection, int pidfd)
{
    char marker[] = "P1";
    struct iovec data = { .iov_base = marker, .iov_len = 2 };
    union {
        struct cmsghdr alignment;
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
    return sendmsg(connection, &message, MSG_NOSIGNAL) == 2;
}

int main(int argc, char **argv)
{
    if (argc < 2 || argv[1][0] < '1' || argv[1][0] > '9') return 2;
    char *path;
    long server_pid = strtol(argv[1], &path, 10);
    struct sockaddr_un address = { .sun_family = AF_UNIX };
    if (server_pid <= 0 || *path++ != ':' || *path != '/' || strlen(path) >= sizeof(address.sun_path)) return 2;
    memcpy(address.sun_path, path, strlen(path) + 1);

    int connection = socket(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC, 0);
    struct timeval timeout = { .tv_sec = 10 };
    if (connection < 0 || setsockopt(connection, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout)) != 0 ||
        setsockopt(connection, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout)) != 0 ||
        connect(connection, (struct sockaddr *)&address, sizeof(address)) != 0) return 3;

    struct ucred server;
    socklen_t length = sizeof(server);
    if (getsockopt(connection, SOL_SOCKET, SO_PEERCRED, &server, &length) != 0 || length != sizeof(server) ||
        server.pid != server_pid || server.uid != geteuid() || server.gid != getegid()) return 3;

    int pidfd = (int)syscall(SYS_pidfd_open, getpid(), 0);
    if (pidfd == -1 || !send_pin(connection, pidfd)) return 4;
    close(pidfd);

    char manifest[4097];
    ssize_t received = recv(connection, manifest, sizeof(manifest) - 1, MSG_TRUNC);
    if (received < 3 || (size_t)received >= sizeof(manifest) || memcmp(manifest, "M1", 2) != 0 ||
        memchr(manifest + 2, '\0', (size_t)received - 2) != NULL) return 5;
    manifest[received] = '\0';
    struct stat target;
    if (stat(manifest + 2, &target) != 0 || !S_ISREG(target.st_mode) ||
        (target.st_mode & (S_ISUID | S_ISGID)) != 0 || access(manifest + 2, X_OK) != 0) return 5;
    if (getxattr(manifest + 2, "security.capability", NULL, 0) >= 0 || (errno != ENODATA && errno != ENOTSUP)) return 5;
    if (send(connection, "R", 1, MSG_NOSIGNAL) != 1) return 5;
    char commit;
    if (recv(connection, &commit, 1, MSG_TRUNC) != 1 || commit != 'C') return 6;

    argv[1] = manifest + 2;
    execve(argv[1], argv + 1, environ);
    uint32_t failure = (uint32_t)errno;
    unsigned char report[] = { 'E', (unsigned char)failure, (unsigned char)(failure >> 8),
        (unsigned char)(failure >> 16), (unsigned char)(failure >> 24) };
    (void)send(connection, report, sizeof(report), MSG_NOSIGNAL);
    return 7;
}
