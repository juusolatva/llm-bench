#include <dlfcn.h>
#include <sanitizer/common_interface_defs.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
char *join_path(const char *a, const char *b);

static int harness_fails;
/* malloc that exits instead of returning NULL, so a failed allocation isn't blamed on the solution. */
static void *harness_alloc(size_t n) {
    void *p = malloc(n);
    if (!p) { fputs("harness: allocation failed\n", stderr); exit(2); }
    return p;
}
static char *harness_dup(const char *s) { size_t n = strlen(s) + 1; char *d = harness_alloc(n); memcpy(d, s, n); return d; }
/* The call in progress, named when a sanitizer stops the program (its report names only lines of the harness). */
static const char *harness_a, *harness_b;
static void harness_on_death(void) {
    fprintf(stderr, "the sanitizer stopped the program during join_path(\"%s\", \"%s\") or while the harness read its "
            "result (e.g. a result that is not NUL-terminated)\n", harness_a, harness_b);
}
static void harness_t(const char *a, const char *b, const char *want) {
    char *ha = harness_dup(a), *hb = harness_dup(b);  /* exact-size heap copies: ASan catches over-reads */
    harness_a = a, harness_b = b;
    char *r = join_path(ha, hb);
    if (!r || strcmp(r, want) != 0) {
        fprintf(stderr, "join_path(\"%s\", \"%s\"): got \"%s\", want \"%s\"\n", a, b, r ? r : "(null)", want);
        harness_fails++;
    }
    free(r); free(ha); free(hb);
}
int main(void) {
    __sanitizer_set_death_callback(harness_on_death);
    /* libubsan keeps its own death callback (for UBSan reports): set it too. */
    void *harness_ub = dlopen("libubsan.so.1", RTLD_NOW | RTLD_NOLOAD);
    void (*harness_set)(void (*)(void)) = harness_ub ? (void (*)(void (*)(void)))dlsym(harness_ub, "__sanitizer_set_death_callback") : NULL;
    if (harness_set) harness_set(harness_on_death);
    harness_t("usr", "bin", "usr/bin");
    harness_t("usr/", "bin", "usr/bin");
    harness_t("usr///", "bin", "usr/bin");
    harness_t("/", "etc", "/etc");
    harness_t("///", "etc", "/etc");
    harness_t("a", "/etc", "/etc");
    harness_t("", "x", "x");
    harness_t("x", "", "x");
    harness_t("x/", "", "x/");
    harness_t("", "", "");
    harness_t("a/b", "c/d/", "a/b/c/d/");
    if (harness_fails) return 1;
    puts("harness: all checks passed");
    return 0;
}
