#include <dlfcn.h>
/* Weak, so the harness still links where dlopen needs -ldl (glibc < 2.34); it then skips the libubsan step.
   Both are checked: ASan's runtime has its own dlopen, so dlopen can resolve where dlsym doesn't. */
#pragma weak dlopen
#pragma weak dlsym
#include <sanitizer/common_interface_defs.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
int eval_expr(const char *s, long *out);

static int harness_fails;
/* malloc that exits instead of returning NULL, so a failed allocation isn't blamed on the solution. */
static void *harness_alloc(size_t n) {
    void *p = malloc(n);
    if (!p) { fputs("harness: allocation failed\n", stderr); exit(2); }
    return p;
}
/* Print s in double quotes with control characters escaped (\n, \r, \t, \xNN), so whitespace in inputs is visible. */
static void harness_put_escaped(const char *s) {
    fputc('"', stderr);
    for (; *s; s++) {
        if (*s == '\n') fputs("\\n", stderr);
        else if (*s == '\r') fputs("\\r", stderr);
        else if (*s == '\t') fputs("\\t", stderr);
        else if (*s == '"' || *s == '\\') fprintf(stderr, "\\%c", *s);
        else if ((unsigned char)*s < 0x20 || *s == 0x7f) fprintf(stderr, "\\x%02x", (unsigned char)*s);
        else fputc(*s, stderr);
    }
    fputc('"', stderr);
}
/* The call in progress (NULL between calls), named when a sanitizer stops the program (its report names only lines
   of the harness). */
static const char *harness_expr;
static void harness_on_death(void) {
    if (!harness_expr) {
        fputs("the sanitizer stopped the program when no call was in progress: at exit, LeakSanitizer reports memory "
              "that was allocated but never freed (its stack above shows where)\n", stderr);
        return;
    }
    fputs("the sanitizer stopped the program during eval_expr(", stderr);
    harness_put_escaped(harness_expr);
    fputs(", &out)\n", stderr);
}
/* Install cb as the sanitizers' death callback. libubsan keeps its own copy of it (for UBSan reports), so it is set
   there too. */
static void harness_set_death_callback(void (*cb)(void)) {
    __sanitizer_set_death_callback(cb);
    void *ub = dlopen && dlsym ? dlopen("libubsan.so.1", RTLD_NOW | RTLD_NOLOAD) : NULL;
    void (*set)(void (*)(void)) = ub ? (void (*)(void (*)(void)))dlsym(ub, "__sanitizer_set_death_callback") : NULL;
    if (set) set(cb);
}
/* Check eval_expr(expr): want_rc 0 with result want, or -1 with *out left unchanged. */
static void harness_t(const char *expr, int want_rc, long want) {
    size_t n = strlen(expr) + 1;
    char *s = harness_alloc(n);       /* exact-size heap copy: ASan catches over-reads */
    memcpy(s, expr, n);
    long out = 12345;
    harness_expr = expr;
    int rc = eval_expr(s, &out);
    harness_expr = NULL;
    if (rc != want_rc || (want_rc == 0 && out != want) || (want_rc != 0 && out != 12345)) {
        fputs("eval_expr(", stderr);
        harness_put_escaped(expr);
        fprintf(stderr, ", &out): got rc=%d out=%ld, want rc=%d", rc, out, want_rc);
        if (want_rc == 0) fprintf(stderr, " out=%ld\n", want);
        else fprintf(stderr, " and *out unchanged (12345)\n");
        harness_fails++;
    }
    free(s);
}
int main(void) {
    harness_set_death_callback(harness_on_death);
    harness_t("1+2*3", 0, 7);
    harness_t("(1+2)*3", 0, 9);
    harness_t(" 10 / 3 ", 0, 3);
    harness_t("-7/2", 0, -3);
    harness_t("7-2-1", 0, 4);
    harness_t("100/10/5", 0, 2);
    harness_t("-(2+3)*2", 0, -10);
    harness_t("2*-3", 0, -6);
    harness_t("-2*3", 0, -6);
    harness_t("--2", 0, 2);
    harness_t("2 - -2", 0, 4);
    harness_t("0", 0, 0);
    harness_t("((42))", 0, 42);
    harness_t("007", 0, 7);
    harness_t("010", 0, 10);
    harness_t("08", 0, 8);
    harness_t("-2+3", 0, 1);
    harness_t("2*-3+1", 0, -5);
    harness_t("20/-4*2", 0, -10);
    harness_t("3000000000 * 2", 0, 6000000000L);
    harness_t("1 + 2 * (3 - 4) / 2 - 8", 0, -8);
    harness_t("- 2", 0, -2);
    harness_t("- ( - 2 )", 0, 2);
    harness_t("- - 2", 0, 2);
    harness_t("", -1, 0);
    harness_t("   ", -1, 0);
    harness_t("1+", -1, 0);
    harness_t("*2", -1, 0);
    harness_t("+1", -1, 0);
    harness_t("(1", -1, 0);
    harness_t("1)", -1, 0);
    harness_t("()", -1, 0);
    harness_t("1 2", -1, 0);
    harness_t("2*(3+)", -1, 0);
    harness_t("2*(3+)4", -1, 0);
    harness_t("1 + () 2", -1, 0);
    harness_t("3 + (-) 2", -1, 0);
    harness_t("1(+2)", -1, 0);
    harness_t("(1)(2)", -1, 0);
    harness_t("2 (3)", -1, 0);
    harness_t("-", -1, 0);
    harness_t("1-", -1, 0);
    harness_t("1 - -", -1, 0);
    harness_t("1 + +2", -1, 0);
    harness_t("(+1)", -1, 0);
    harness_t("1/0", -1, 0);
    harness_t("5/(2-2)", -1, 0);
    harness_t("4 % 2", -1, 0);
    harness_t("x", -1, 0);
    harness_t("1\t+ 2", -1, 0);
    harness_t("\t1", -1, 0);
    harness_t("1 +\n2", -1, 0);
    harness_t("(1)\r", -1, 0);
    if (harness_fails) return 1;
    puts("harness: all checks passed");
    return 0;
}
