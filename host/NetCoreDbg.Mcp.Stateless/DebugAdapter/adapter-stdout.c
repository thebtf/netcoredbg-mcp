#define _POSIX_C_SOURCE 200809L

#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

int main(int argc, char *argv[])
{
    if (argc < 3 || argv[argc - 1][0] != '\0') {
        fputs("Expected a guardian command ending in a stdout descriptor slot.\n", stderr);
        return EXIT_FAILURE;
    }

    // CoreCLR duplicates fd 1 before managed startup. Pass the pipe separately so it duplicates /dev/null instead.
    int writer;
    do {
        writer = fcntl(STDOUT_FILENO, F_DUPFD, STDERR_FILENO + 1);
    } while (writer == -1 && errno == EINTR);
    if (writer == -1) {
        perror("Could not retain the debugger stdout pipe");
        return EXIT_FAILURE;
    }

    if (freopen("/dev/null", "w", stdout) == NULL) {
        perror("Could not detach the guardian from the debugger stdout pipe");
        close(writer);
        return EXIT_FAILURE;
    }

    char descriptor[3 * sizeof(writer) + 1];
    snprintf(descriptor, sizeof(descriptor), "%d", writer);
    argv[argc - 1] = descriptor;
    execv(argv[1], argv + 1);

    int error = errno;
    close(writer);
    fprintf(stderr, "Could not exec debugger guardian '%s': %s\n", argv[1], strerror(error));
    return EXIT_FAILURE;
}
