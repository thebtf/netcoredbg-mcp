#define _GNU_SOURCE
#include <elf.h>
#include <errno.h>
#include <fcntl.h>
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

static int receive_recipe(int connection, char *manifest, size_t capacity)
{
    struct iovec data = { .iov_base = manifest, .iov_len = capacity - 1 };
    union {
        struct cmsghdr alignment;
        char bytes[CMSG_SPACE(sizeof(int))];
    } control = { 0 };
    struct msghdr message = {
        .msg_iov = &data, .msg_iovlen = 1,
        .msg_control = control.bytes, .msg_controllen = sizeof(control.bytes),
    };
    ssize_t received = recvmsg(connection, &message, MSG_CMSG_CLOEXEC);
    if (received < 3 || (message.msg_flags & (MSG_TRUNC | MSG_CTRUNC)) != 0 ||
        memcmp(manifest, "M2", 2) != 0 || memchr(manifest + 2, '\0', (size_t)received - 2) != NULL) return -1;

    struct cmsghdr *header = CMSG_FIRSTHDR(&message);
    if (header == NULL || header->cmsg_level != SOL_SOCKET || header->cmsg_type != SCM_RIGHTS ||
        header->cmsg_len != CMSG_LEN(sizeof(int)) || CMSG_NXTHDR(&message, header) != NULL) return -1;
    int descriptor;
    memcpy(&descriptor, CMSG_DATA(header), sizeof(descriptor));
    manifest[received] = '\0';
    return descriptor;
}

static int admitted_image(int descriptor)
{
    struct stat file;
    unsigned char header[20];
#if defined(__x86_64__)
    const unsigned int machine = EM_X86_64;
#elif defined(__aarch64__)
    const unsigned int machine = EM_AARCH64;
#else
#error Unsupported Linux launch helper architecture
#endif
    return fcntl(descriptor, F_GETFD) == FD_CLOEXEC &&
        fstat(descriptor, &file) == 0 && S_ISREG(file.st_mode) && (file.st_mode & (S_ISUID | S_ISGID)) == 0 &&
        pread(descriptor, header, sizeof(header), 0) == (ssize_t)sizeof(header) &&
        memcmp(header, ELFMAG "\2\1", SELFMAG + 2) == 0 && header[18] == machine && header[19] == 0 &&
        fgetxattr(descriptor, "security.capability", NULL, 0) < 0 && (errno == ENODATA || errno == ENOTSUP);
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
    int target = receive_recipe(connection, manifest, sizeof(manifest));
    if (target < 0 || !admitted_image(target) || send(connection, "R", 1, MSG_NOSIGNAL) != 1) return 5;
    char commit;
    struct iovec command = { .iov_base = &commit, .iov_len = 1 };
    struct msghdr packet = { .msg_iov = &command, .msg_iovlen = 1 };
    if (recvmsg(connection, &packet, 0) != 1 || (packet.msg_flags & (MSG_TRUNC | MSG_CTRUNC)) != 0 || commit != 'C') return 6;

    argv[1] = manifest + 2;
    uint32_t failure = EACCES;
    if (admitted_image(target)) {
        (void)syscall(SYS_execveat, target, "", argv + 1, environ, AT_EMPTY_PATH);
        failure = (uint32_t)errno;
    }
    close(target);
    unsigned char report[] = { 'E', (unsigned char)failure, (unsigned char)(failure >> 8),
        (unsigned char)(failure >> 16), (unsigned char)(failure >> 24) };
    (void)send(connection, report, sizeof(report), MSG_NOSIGNAL);
    return 7;
}
