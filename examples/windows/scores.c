// Small Windows console program for the dap-mcp "windows" adapter smoke test.
// Normal run: reads a name from stdin. With --wait it spins until a debugger
// attaches and clears keep_waiting (for the attach test).
// Under lldb-dap stdout is a pipe, which the C runtime fully buffers, so output
// would only show up at exit; setvbuf makes it appear as it is printed.
#include <stdio.h>
#include <string.h>
#include <windows.h>

struct Player {
    const char *name;
    int scores[3];
};

static volatile int keep_waiting = 1;

static int sum_scores(const struct Player *player) {
    int total = 0;
    for (int index = 0; index < 3; ++index) {
        total += player->scores[index];
    }
    return total;
}

int main(int argc, char **argv) {
    struct Player players[2] = {{"alice", {10, 20, 30}}, {"bob", {5, 5, 5}}};
    char name[32] = "";
    setvbuf(stdout, NULL, _IONBF, 0);
    if (argc > 1 && strcmp(argv[1], "--wait") == 0) {
        while (keep_waiting) {
            Sleep(100);
        }
        strcpy(name, "attached");
    } else {
        printf("name? ");
        if (fgets(name, sizeof name, stdin)) {
            name[strcspn(name, "\r\n")] = '\0';
        }
    }
    int best = 0;
    for (int index = 0; index < 2; ++index) {
        int total = sum_scores(&players[index]);
        printf("%s: %d\n", players[index].name, total);
        if (total > best) {
            best = total;
        }
    }
    printf("hello %s, best %d\n", name, best);
    return best % 7;
}
