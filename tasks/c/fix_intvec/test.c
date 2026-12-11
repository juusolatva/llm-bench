#include <dlfcn.h>
/* Weak, so the harness still links where dlopen needs -ldl (glibc < 2.34); it then skips the libubsan step.
   Both are checked: ASan's runtime has its own dlopen, so dlopen can resolve where dlsym doesn't. */
#pragma weak dlopen
#pragma weak dlsym
#include <sanitizer/common_interface_defs.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
typedef struct { int *data; size_t len, cap; } intvec;
void iv_init(intvec *v);
int iv_push(intvec *v, int x);
int iv_remove_at(intvec *v, size_t i);
void iv_free(intvec *v);

#define HARNESS_CHECK(c, ...) do { if (!(c)) { fprintf(stderr, "FAIL: " __VA_ARGS__); fputc('\n', stderr); harness_doing = NULL; exit(1); } } while (0)

/* The operation in progress (NULL after the last one or a failed check), named when a sanitizer stops the program (its
   report names only lines of the harness). */
static const char *harness_doing = "";
static void harness_on_death(void) {
    if (!harness_doing) {
        fputs("the sanitizer stopped the program when no operation was in progress: at exit, LeakSanitizer reports "
              "memory that was allocated but never freed (its stack above shows where)\n", stderr);
        return;
    }
    fprintf(stderr, "the sanitizer stopped the program during, or while the harness checked the result of: %s\n", harness_doing);
}

/* Install cb as the sanitizers' death callback. libubsan keeps its own copy of it (for UBSan reports), so it is set
   there too. */
static void harness_set_death_callback(void (*cb)(void)) {
    __sanitizer_set_death_callback(cb);
    void *ub = dlopen && dlsym ? dlopen("libubsan.so.1", RTLD_NOW | RTLD_NOLOAD) : NULL;
    void (*set)(void (*)(void)) = ub ? (void (*)(void (*)(void)))dlsym(ub, "__sanitizer_set_death_callback") : NULL;
    if (set) set(cb);
}
/* Shrink f's allocation to exactly its len elements (cap = len). A failure is the harness's own, so no operation is
   named for it. */
static void harness_shrink(intvec *f) {
    int *shrunk = realloc(f->data, f->len * sizeof *f->data);
    if (!shrunk) {
        harness_doing = NULL;
        fputs("harness: allocation failed\n", stderr);
        exit(2);
    }
    f->data = shrunk;
    f->cap = f->len;
}
int main(void) {
    harness_set_death_callback(harness_on_death);
    harness_doing = "iv_init(v); iv_remove_at(v, 0) on an empty vector";
    intvec e; iv_init(&e);
    int rc = iv_remove_at(&e, 0);
    HARNESS_CHECK(rc == -1, "iv_remove_at(v, 0) on an empty vector: got %d, want -1", rc);
    harness_doing = "iv_free(v) of an empty vector";
    iv_free(&e);

    intvec v; iv_init(&v);
    int ref[1000]; size_t n = 0;
    harness_doing = "iv_init(v); iv_push(v, i) for i = 0..999 in order";
    for (int i = 0; i < 1000; i++) {
        rc = iv_push(&v, i);
        HARNESS_CHECK(rc == 0, "iv_push(v, %d) (pushing 0, 1, 2, ... in order): got %d, want 0", i, rc);
        ref[n++] = i;
    }
    HARNESS_CHECK(v.len == 1000, "after pushing 0..999: len = %zu, want 1000", v.len);
    for (size_t j = 0; j < n; j++)
        HARNESS_CHECK(v.data[j] == ref[j], "after pushing 0..999: data[%zu] = %d, want %d", j, v.data[j], ref[j]);
    size_t idx[] = {0, 998, 500, 1, 250};
    char doing[160];
    char done[64] = "";               /* indices removed so far, for messages */
    for (size_t k = 0; k < sizeof idx / sizeof idx[0]; k++) {
        size_t i = idx[k] < n ? idx[k] : n - 1;
        snprintf(doing, sizeof doing, "after pushing 0..999: iv_remove_at(v, %zu) with len %zu", i, n);
        harness_doing = doing;
        rc = iv_remove_at(&v, i);
        HARNESS_CHECK(rc == 0, "iv_remove_at(v, %zu) with len %zu: got %d, want 0", i, n, rc);
        for (size_t j = i; j + 1 < n; j++) ref[j] = ref[j + 1];
        n--;
        snprintf(done + strlen(done), sizeof done - strlen(done), "%s%zu", k ? ", " : "", i);
        HARNESS_CHECK(v.len == n, "after pushing 0..999 and iv_remove_at at indices %s: len = %zu, want %zu",
                      done, v.len, n);
        for (size_t j = 0; j < n; j++)
            HARNESS_CHECK(v.data[j] == ref[j], "after pushing 0..999 and iv_remove_at at indices %s: "
                          "data[%zu] = %d, want %d", done, j, v.data[j], ref[j]);
    }
    harness_doing = "iv_remove_at(v, len) (out of range)";
    rc = iv_remove_at(&v, v.len);
    HARNESS_CHECK(rc == -1, "iv_remove_at(v, len) with len %zu: got %d, want -1", n, rc);
    harness_doing = "iv_remove_at(v, len + 5) (out of range)";
    rc = iv_remove_at(&v, v.len + 5);
    HARNESS_CHECK(rc == -1, "iv_remove_at(v, len + 5) with len %zu: got %d, want -1", n, rc);
    HARNESS_CHECK(v.len == n, "after out-of-range iv_remove_at calls: len = %zu, want %zu", v.len, n);
    harness_doing = "iv_remove_at(v, len - 1)";
    rc = iv_remove_at(&v, v.len - 1);
    HARNESS_CHECK(rc == 0 && v.len == n - 1, "iv_remove_at(v, len - 1) with len %zu: got %d and len %zu, want 0 and len %zu",
                  n, rc, v.len, n - 1);
    harness_doing = "iv_free(v)";
    iv_free(&v);

    /* The harness shrinks the allocation to exactly len elements (cap = len), so any read or write past len is
       out of bounds and ASan reports it, whatever the growth policy. */
    harness_doing = "iv_init(f); iv_push(f, i) for i = 0..99 in order";
    intvec f; iv_init(&f);
    for (int i = 0; i < 100; i++) {
        rc = iv_push(&f, i);
        HARNESS_CHECK(rc == 0, "iv_push(f, %d) (pushing 0, 1, 2, ... in order): got %d, want 0", i, rc);
    }
    HARNESS_CHECK(f.len == 100, "after pushing 0..99: len = %zu, want 100", f.len);
    for (int round = 0; round < 2; round++) {
        harness_shrink(&f);
        n = f.len;
        size_t i = round == 0 ? 0 : n - 1;
        snprintf(doing, sizeof doing, "iv_remove_at(f, %zu) with len == cap == %zu (allocation shrunk to len elements, "
                 "after pushing 0..99%s)", i, n, round ? " and iv_remove_at(f, 0)" : "");
        harness_doing = doing;
        rc = iv_remove_at(&f, i);
        HARNESS_CHECK(rc == 0 && f.len == n - 1, "iv_remove_at(f, %zu) with len == cap == %zu (allocation shrunk to "
                      "len elements): got %d and len %zu, want 0 and len %zu", i, n, rc, f.len, n - 1);
        for (size_t j = 0; j < f.len; j++)
            HARNESS_CHECK(f.data[j] == (int)j + 1, "after pushing 0..99, iv_remove_at(f, 0)%s: data[%zu] = %d, "
                          "want %d", round ? " and iv_remove_at(f, len - 1)" : "", j, f.data[j], (int)j + 1);
    }
    harness_doing = "iv_free(f)";
    iv_free(&f);
    harness_doing = NULL;
    puts("harness: all checks passed");
    return 0;
}
