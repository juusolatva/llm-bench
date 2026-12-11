#include <dlfcn.h>
/* Weak, so the harness still links where dlopen needs -ldl (glibc < 2.34); it then skips the libubsan step.
   Both are checked: ASan's runtime has its own dlopen, so dlopen can resolve where dlsym doesn't. */
#pragma weak dlopen
#pragma weak dlsym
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
/* The call in progress (NULL between calls), named when a sanitizer stops the program (its report names only lines
   of the harness). */
static const char *harness_a, *harness_b;
static void harness_on_death(void) {
    if (!harness_a) {
        fputs("the sanitizer stopped the program when no call was in progress: at exit, LeakSanitizer reports memory "
              "that was allocated but never freed (its stack above shows where)\n", stderr);
        return;
    }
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
    harness_a = harness_b = NULL;
}
/* Install cb as the sanitizers' death callback. libubsan keeps its own copy of it (for UBSan reports), so it is set
   there too. */
static void harness_set_death_callback(void (*cb)(void)) {
    __sanitizer_set_death_callback(cb);
    void *ub = dlopen && dlsym ? dlopen("libubsan.so.1", RTLD_NOW | RTLD_NOLOAD) : NULL;
    void (*set)(void (*)(void)) = ub ? (void (*)(void (*)(void)))dlsym(ub, "__sanitizer_set_death_callback") : NULL;
    if (set) set(cb);
}
int main(void) {
    harness_set_death_callback(harness_on_death);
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
