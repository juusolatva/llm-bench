#include "solution.hpp"
#include <cstdio>
#include <cstdlib>
#include <dlfcn.h>
// Weak, so the harness still links where dlopen needs -ldl (glibc < 2.34); it then skips the libubsan step.
// Both are checked: ASan's runtime has its own dlopen, so dlopen can resolve where dlsym doesn't.
#pragma weak dlopen
#pragma weak dlsym
#include <sanitizer/common_interface_defs.h>
#include <string>
#include <utility>
#include <vector>

#define HARNESS_CHECK(c, ...) do { if (!(c)) { std::fprintf(stderr, "FAIL: " __VA_ARGS__); std::fputc('\n', stderr); harness_doing = nullptr; std::exit(1); } } while (0)

// The operation in progress (null after the last check or a failed one), named when a sanitizer stops the program (its
// report names only lines of the harness).
static const char* harness_doing = "";
static void harness_on_death(void) {
    if (!harness_doing) {
        std::fputs("the sanitizer stopped the program after the last check: at the end of main, where its Buffer objects "
                   "and vectors are destroyed, or at exit, where LeakSanitizer reports memory that was allocated but "
                   "never freed (its stack above shows where)\n", stderr);
        return;
    }
    std::fprintf(stderr, "the sanitizer stopped the program during, while the harness checked the result of, or at the end of the "
                 "block that began with: %s\n", harness_doing);
}

// Install cb as the sanitizers' death callback. libubsan keeps its own copy of it (for UBSan reports, such as memcpy
// from a null pointer), so it is set there too.
static void harness_set_death_callback(void (*cb)()) {
    __sanitizer_set_death_callback(cb);
    void* ub = dlopen && dlsym ? dlopen("libubsan.so.1", RTLD_NOW | RTLD_NOLOAD) : nullptr;
    auto set = ub ? reinterpret_cast<void (*)(void (*)())>(dlsym(ub, "__sanitizer_set_death_callback")) : nullptr;
    if (set) set(cb);
}

// Installed before main runs.
static const bool harness_callback_set = (harness_set_death_callback(harness_on_death), true);

// b[i] as an int for failure messages; -1 if i >= b.size() (the solution's size() may be wrong).
static int harness_at(const Buffer& b, std::size_t i) { return i < b.size() ? b[i] : -1; }

// Whether b has exactly the bytes of want: the same size and contents.
static bool harness_holds(const Buffer& b, const std::string& want) {
    if (b.size() != want.size()) return false;
    for (std::size_t i = 0; i < want.size(); i++)
        if (b[i] != want[i]) return false;
    return true;
}

// b's size and (up to 16 of) its bytes for failure messages, e.g. size() = 4, bytes "wx\0\0".
static std::string harness_desc(const Buffer& b) {
    char buf[24];
    std::snprintf(buf, sizeof buf, "%zu", b.size());
    std::string s = std::string("size() = ") + buf + ", bytes \"";
    for (std::size_t i = 0; i < b.size() && i < 16; i++) {
        unsigned char c = static_cast<unsigned char>(b[i]);
        if (c >= 32 && c < 127 && c != '"' && c != '\\') {
            s += static_cast<char>(c);
        } else {
            std::snprintf(buf, sizeof buf, "\\x%02x", c);
            s += buf;
        }
    }
    return s + (b.size() > 16 ? "\"..." : "\"");
}

// The last check, then the final line. The check is a move assignment from a source that is then destroyed as it is:
// the source must no longer own the memory it gave away (a double free otherwise). The marker is cleared before the
// final line, so a crash in main's closing destructors or a leak report at exit isn't blamed on a check.
static void harness_finish() {
    {
        harness_doing = "{ Buffer s(4); s[0] = 'z'; Buffer d(1); d = std::move(s); } (s and d are destroyed at the end "
                        "of the block)";
        Buffer s(4);
        s[0] = 'z';
        Buffer d(1);
        d = std::move(s);
        HARNESS_CHECK(harness_holds(d, std::string("z\0\0\0", 4)) && s.size() == 0,
                      "Buffer s(4); s[0] = 'z'; Buffer d(1); d = std::move(s): d has %s and s.size() = %zu; want "
                      "\"z\\x00\\x00\\x00\" and 0", harness_desc(d).c_str(), s.size());
    }
    harness_doing = nullptr;
    std::puts("harness: all checks passed");
}

int main() {
    harness_doing = "Buffer a(4)"; Buffer a(4);
    HARNESS_CHECK(harness_holds(a, std::string(4, '\0')), "Buffer a(4): %s; want size() 4 and zero-filled",
                  harness_desc(a).c_str());
    for (int i = 0; i < 4; i++) a[i] = "wxyz"[i];
    {
        harness_doing = "Buffer b = a (a has the 4 bytes \"wxyz\")"; Buffer b = a;
        HARNESS_CHECK(harness_holds(b, "wxyz"), "Buffer b = a (a has the 4 bytes \"wxyz\"): b has %s; want \"wxyz\"",
                      harness_desc(b).c_str());
        b[0] = 'y';
        HARNESS_CHECK(harness_holds(a, "wxyz"),
                      "Buffer b = a; b[0] = 'y' (a had \"wxyz\"): a has %s, want \"wxyz\"; copies must be independent",
                      harness_desc(a).c_str());
        HARNESS_CHECK(b.data() != a.data(), "Buffer b = a: b.data() == a.data(); a copy must have its own memory");
    }
    HARNESS_CHECK(harness_holds(a, "wxyz"), "after a copy of a (\"wxyz\") was destroyed: a has %s, want \"wxyz\"",
                  harness_desc(a).c_str());
    {
        harness_doing = "Buffer c(2); c = a (a has the 4 bytes \"wxyz\")"; Buffer c(2);
        c = a;
        HARNESS_CHECK(harness_holds(c, "wxyz"), "Buffer c(2); c = a (a has the 4 bytes \"wxyz\"): c has %s; want \"wxyz\"",
                      harness_desc(c).c_str());
        c[1] = '!';
        HARNESS_CHECK(harness_holds(a, "wxyz"),
                      "c = a; c[1] = '!' (a had \"wxyz\"): a has %s, want \"wxyz\"; copy assignment must make an "
                      "independent copy", harness_desc(a).c_str());
    }
    Buffer& ref = a;
    harness_doing = "self-assignment a = a (a has \"wxyz\")"; a = ref;
    HARNESS_CHECK(harness_holds(a, "wxyz"), "self-assignment a = a (a has \"wxyz\"): a has %s; want \"wxyz\"",
                  harness_desc(a).c_str());

    char* p = a.data();
    harness_doing = "Buffer m(std::move(a)) (a has size 4)"; Buffer m(std::move(a));
    HARNESS_CHECK(m.data() == p && m.size() == 4,
                  "Buffer m(std::move(a)) (a has size 4): m.size() = %zu, m.data() %s a's old data(); want 4 and the "
                  "same pointer (move must transfer the memory, not copy it)", m.size(), m.data() == p ? "==" : "!=");
    HARNESS_CHECK(a.size() == 0, "Buffer m(std::move(a)): moved-from a.size() = %zu, want 0", a.size());
    harness_doing = "Buffer n(1); n = std::move(m) (m has \"wxyz\")"; Buffer n(1);
    n = std::move(m);
    HARNESS_CHECK(n.data() == p && harness_holds(n, "wxyz"),
                  "Buffer n(1); n = std::move(m) (m has \"wxyz\"): n has %s, n.data() %s m's old data(); want \"wxyz\" "
                  "and the same pointer (move assignment must transfer the memory)",
                  harness_desc(n).c_str(), n.data() == p ? "==" : "!=");
    HARNESS_CHECK(m.size() == 0, "n = std::move(m): moved-from m.size() = %zu, want 0", m.size());
    {
        harness_doing = "Buffer e = m (m was moved from, m.size() == 0)"; Buffer e = m;  // copies of an empty, moved-from Buffer
        HARNESS_CHECK(e.size() == 0, "Buffer e = m (m was moved from): e.size() = %zu, want 0", e.size());
        harness_doing = "Buffer f(3); f = m (m was moved from, m.size() == 0)"; Buffer f(3);
        f = m;
        HARNESS_CHECK(f.size() == 0, "Buffer f(3); f = m (m was moved from): f.size() = %zu, want 0", f.size());
        harness_doing = "Buffer z(0); Buffer z2 = z; z2 = z"; Buffer z(0);  // and of a Buffer of size 0
        Buffer z2 = z;
        z2 = z;
        HARNESS_CHECK(z2.size() == 0, "Buffer z(0); Buffer z2 = z; z2 = z: z2.size() = %zu, want 0", z2.size());
        harness_doing = "m = n (m was moved from, n has \"wxyz\")"; m = n;
        HARNESS_CHECK(harness_holds(m, "wxyz") && m.data() != n.data(),
                      "m = n (m was moved from, n has \"wxyz\"): m has %s; want \"wxyz\" in its own memory",
                      harness_desc(m).c_str());
    }

    // Buffers of 16 bytes with distinct first and last bytes, so a copy of only part of the bytes is caught.
    harness_doing = "std::vector<Buffer> v; for i in 0..99: Buffer t(16); v.push_back(t); v.push_back(std::move(t))"; std::vector<Buffer> v;
    for (int i = 0; i < 100; i++) {
        Buffer t(16);
        t[0] = char(i);
        t[15] = char(i + 1);
        v.push_back(t);
        v.push_back(std::move(t));
    }
    for (int i = 0; i < 100; i++)
        HARNESS_CHECK(harness_at(v[2 * i], 0) == i && harness_at(v[2 * i], 15) == i + 1 &&
                      harness_at(v[2 * i + 1], 0) == i && harness_at(v[2 * i + 1], 15) == i + 1,
                      "std::vector<Buffer> v; for i in 0..99: Buffer t(16); t[0] = i; t[15] = i + 1; v.push_back(t); "
                      "v.push_back(std::move(t)): v[%d][0] = %d, v[%d][15] = %d, v[%d][0] = %d, v[%d][15] = %d; want "
                      "%d, %d, %d and %d", 2 * i, harness_at(v[2 * i], 0), 2 * i, harness_at(v[2 * i], 15), 2 * i + 1,
                      harness_at(v[2 * i + 1], 0), 2 * i + 1, harness_at(v[2 * i + 1], 15), i, i + 1, i, i + 1);
    harness_doing = "std::vector<Buffer> w = v (copy of that vector)"; std::vector<Buffer> w = v;
    HARNESS_CHECK(w.size() == 200 && harness_at(w[10], 0) == 5 && harness_at(w[10], 15) == 6,
                  "copy w = v of that vector: w.size() = %zu, w[10][0] = %d, w[10][15] = %d; want 200, 5 and 6",
                  w.size(), w.size() > 10 ? harness_at(w[10], 0) : -1, w.size() > 10 ? harness_at(w[10], 15) : -1);
    harness_finish();
}
