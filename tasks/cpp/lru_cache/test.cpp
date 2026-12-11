#include "solution.hpp"
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <dlfcn.h>
// Weak, so the harness still links where dlopen needs -ldl (glibc < 2.34); it then skips the libubsan step.
// Both are checked: ASan's runtime has its own dlopen, so dlopen can resolve where dlsym doesn't.
#pragma weak dlopen
#pragma weak dlsym
#include <functional>
#include <optional>
#include <sanitizer/common_interface_defs.h>
#include <string>
#include <utility>

static std::string harness_text(const std::string& s) { return "\"" + s + "\""; }
static std::string harness_text(int x) { return std::to_string(x); }
template <typename V>
static std::string harness_text(const std::optional<V>& o) { return o ? harness_text(*o) : "std::nullopt"; }

// A key type with only == and std::hash, all the prompt promises: it has no operator<, so a cache built on an ordered
// container (std::map, std::set) doesn't compile with it.
struct harness_key {
    int id;
    bool operator==(const harness_key& other) const { return id == other.id; }
};
template <>
struct std::hash<harness_key> {
    std::size_t operator()(const harness_key& k) const noexcept { return std::hash<int>()(k.id); }
};
static std::string harness_text(const harness_key& k) { return "harness_key{" + std::to_string(k.id) + "}"; }

// The call in progress ("" between calls) and the calls made so far on the cache under test (null if none), named when
// a sanitizer stops the program (its report names only lines of the harness). The string is never destroyed, so the
// callback can still use it when LeakSanitizer runs after the static destructors.
static std::string& harness_doing = *new std::string;
static const std::string* harness_log;
static void harness_on_death(void) {
    if (harness_doing.empty()) {
        std::fputs("the sanitizer stopped the program when no call was in progress: in a destructor at the end of main, "
                   "or at exit, where LeakSanitizer reports memory that was allocated but never freed (its stack above "
                   "shows where)\n", stderr);
        return;
    }
    std::fprintf(stderr, "the sanitizer stopped the program during %s%s%s\n", harness_doing.c_str(),
                 harness_log ? ", after the calls: " : "", harness_log ? harness_log->c_str() : "");
}
// Install cb as the sanitizers' death callback. libubsan keeps its own copy of it (for UBSan reports), so it is set
// there too.
static void harness_set_death_callback(void (*cb)()) {
    __sanitizer_set_death_callback(cb);
    void* ub = dlopen && dlsym ? dlopen("libubsan.so.1", RTLD_NOW | RTLD_NOLOAD) : nullptr;
    auto set = ub ? reinterpret_cast<void (*)(void (*)())>(dlsym(ub, "__sanitizer_set_death_callback")) : nullptr;
    if (set) set(cb);
}
// Installed before main runs.
static const bool harness_callback_set = (harness_set_death_callback(harness_on_death), true);

// Runs calls on an LruCache<K, V> and records them, so a failure can show every call made so far.
template <typename K, typename V = int>
struct harness_cache {
    LruCache<K, V> cache;
    std::string log;
    explicit harness_cache(std::size_t capacity) : cache(capacity), log("LruCache(" + std::to_string(capacity) + ")") {}
    void fail(const std::string& what) {
        std::fprintf(stderr, "FAIL: after %s: %s\n", log.c_str(), what.c_str());
        std::exit(1);
    }
    void put(const K& key, const V& value) {
        harness_log = &log;
        harness_doing = "put(" + harness_text(key) + ", " + harness_text(value) + ")";
        cache.put(key, value);
        harness_doing.clear();
        log += ", put(" + harness_text(key) + ", " + harness_text(value) + ")";
    }
    void get(const K& key, const std::optional<V>& want) {
        harness_log = &log;
        harness_doing = "get(" + harness_text(key) + ")";
        std::optional<V> got = cache.get(key);
        harness_doing.clear();
        if (got != want)
            fail("get(" + harness_text(key) + ") returned " + harness_text(got) + ", want " + harness_text(want));
        log += ", get(" + harness_text(key) + ")";
    }
    void size(std::size_t want) {
        harness_log = &log;
        harness_doing = "size()";
        std::size_t got = std::as_const(cache).size();
        harness_doing.clear();
        if (got != want) fail("size() returned " + std::to_string(got) + ", want " + std::to_string(want));
        log += ", size()";
    }
};

// The timing test; false if it failed.
static bool harness_timing() {
    // Timing: put(i, i) for i < n; from i = capacity / 2 on, every third step also get(i - capacity / 2), which is
    // still cached. The elapsed time is checked every 1000 puts, so an O(capacity) get or put fails here quickly.
    harness_log = nullptr;
    harness_doing = "the timing test: LruCache<int, int>(200000), put(i, i) for i < 600000, and get(i - 100000) after each "
                    "put where i >= 100000 and i % 3 == 0";
    const int capacity = 200000, n = 600000;
    const double limit = 15;
    auto t0 = std::chrono::steady_clock::now();
    LruCache<int, int> big(capacity);
    for (int i = 0; i < n; i++) {
        big.put(i, i);
        if (i >= capacity / 2 && i % 3 == 0) {
            std::optional<int> got = big.get(i - capacity / 2);
            if (got != i - capacity / 2) {
                std::fprintf(stderr, "FAIL: LruCache<int, int>(%d), put(i, i) for i = 0, 1, 2, ... and get(i - %d) "
                             "after each put where i >= %d and i %% 3 == 0: at i = %d, get(%d) returned %s, want %d\n",
                             capacity, capacity / 2, capacity / 2, i, i - capacity / 2, harness_text(got).c_str(),
                             i - capacity / 2);
                return false;
            }
        }
        if (i % 1000 == 999) {
            double secs = std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count();
            if (secs > limit) {
                std::fprintf(stderr, "FAIL: too slow: LruCache<int, int>(%d) took %.1f s (limit %.0f s) for the first "
                             "%d of %d puts and the gets between them; get and put must be O(1) on average\n",
                             capacity, secs, limit, i + 1, n);
                return false;
            }
        }
    }
    if (big.size() != std::size_t(capacity)) {
        std::fprintf(stderr, "FAIL: LruCache<int, int>(%d) after %d puts of distinct keys: size() returned %zu, "
                     "want %d\n", capacity, n, big.size(), capacity);
        return false;
    }
    harness_doing.clear();
    return true;
}
int main() {
    harness_cache<std::string> c(2);
    c.size(0);
    c.get("a", std::nullopt);
    c.put("a", 1);
    c.put("b", 2);
    c.get("a", 1);                                     // a is now most recent
    c.put("c", 3);                                     // evicts b
    c.get("b", std::nullopt);
    c.get("a", 1);
    c.get("c", 3);
    c.put("a", 10);                                    // update, a most recent
    c.put("d", 4);                                     // evicts c
    c.get("c", std::nullopt);
    c.get("a", 10);
    c.get("d", 4);
    c.size(2);

    harness_cache<std::string> u(2);
    u.put("a", 1);
    u.put("b", 2);
    u.put("b", 9);                                     // update at capacity: nothing is evicted
    u.get("a", 1);
    u.get("b", 9);
    u.size(2);

    harness_cache<int> one(1);
    one.put(1, 1);
    one.put(2, 2);
    one.get(1, std::nullopt);
    one.get(2, 2);
    one.size(1);

    harness_cache<harness_key> h(2);
    h.put(harness_key{1}, 1);
    h.put(harness_key{2}, 2);
    h.get(harness_key{1}, 1);
    h.put(harness_key{3}, 3);                          // evicts harness_key{2}
    h.get(harness_key{2}, std::nullopt);
    h.get(harness_key{3}, 3);
    h.size(2);

    harness_cache<int, std::string> s(2);
    s.put(1, "one");
    s.put(2, "two");
    s.get(1, std::string("one"));
    s.put(3, "three");                                 // evicts 2
    s.get(2, std::nullopt);
    s.put(1, "uno");
    s.get(1, std::string("uno"));
    s.get(3, std::string("three"));
    s.size(2);

    if (!harness_timing()) return 1;
    std::puts("harness: all checks passed");
}
