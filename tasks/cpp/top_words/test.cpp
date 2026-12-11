#include "solution.hpp"
#include <cstdio>
#include <dlfcn.h>
// Weak, so the harness still links where dlopen needs -ldl (glibc < 2.34); it then skips the libubsan step.
// Both are checked: ASan's runtime has its own dlopen, so dlopen can resolve where dlsym doesn't.
#pragma weak dlopen
#pragma weak dlsym
#include <sanitizer/common_interface_defs.h>
#include <algorithm>
#include <string>
#include <utility>
#include <vector>

using harness_vec = std::vector<std::pair<std::string, int>>;
static int harness_fails;

// c as it appears inside harness_escaped's quotes.
static std::string harness_escape_char(unsigned char c) {
    char buf[8];
    if (c == '\n') return "\\n";
    if (c == '\r') return "\\r";
    if (c == '\t') return "\\t";
    if (c == '"' || c == '\\') return std::string(1, '\\') + static_cast<char>(c);
    if (c >= 0x20 && c < 0x7f) return std::string(1, static_cast<char>(c));
    std::snprintf(buf, sizeof buf, "\\x%02x", c);
    return buf;
}
// s in double quotes with control characters escaped (\n, \r, \t, \xNN), cut after 60 bytes, so inputs stay readable.
static std::string harness_escaped(const std::string& s) {
    std::string r = "\"";
    for (std::size_t i = 0; i < s.size() && i < 60; i++) r += harness_escape_char(static_cast<unsigned char>(s[i]));
    if (s.size() > 60) return r + "\"... (" + std::to_string(s.size()) + " bytes)";
    return r + "\"";
}
static std::string harness_list(const harness_vec& v) {
    if (v.empty()) return " (nothing)";
    std::string r;
    for (std::size_t i = 0; i < v.size() && i < 12; i++) r += " " + harness_escaped(v[i].first) + ":" + std::to_string(v[i].second);
    if (v.size() > 12) r += " ... (" + std::to_string(v.size()) + " words)";
    return r;
}

// The call in progress (null between calls), named when a sanitizer stops the program (its report names only lines of
// the harness).
static const std::string* harness_text;
static std::size_t harness_n;
static void harness_on_death(void) {
    if (!harness_text) {
        std::fputs("the sanitizer stopped the program when no call was in progress: at exit, LeakSanitizer reports "
                   "memory that was allocated but never freed (its stack above shows where)\n", stderr);
        return;
    }
    std::fprintf(stderr, "the sanitizer stopped the program during top_words(%s, %zu)\n",
                 harness_escaped(*harness_text).c_str(), harness_n);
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

static harness_vec harness_call(const std::string& text, std::size_t n) {
    harness_text = &text;
    harness_n = n;
    auto got = top_words(text, n);
    harness_text = nullptr;
    return got;
}
static void harness_t(const std::string& text, std::size_t n, const harness_vec& want) {
    auto got = harness_call(text, n);
    if (got != want) {
        std::fprintf(stderr, "top_words(%s, %zu): got%s | want%s\n", harness_escaped(text).c_str(), n,
                     harness_list(got).c_str(), harness_list(want).c_str());
        harness_fails++;
    }
}
// The word with alphabetical index i (0 to 675) in harness_many: "aa" .. "zz".
static std::string harness_word(int i) { return std::string(1, char('a' + i / 26)) + char('a' + i % 26); }
// How often that word occurs.
static int harness_count(int i) { return 1 + (i * 7) % 4; }
// v[i] as word:count, or "(nothing)" past its end.
static std::string harness_entry(const harness_vec& v, std::size_t i) {
    return i < v.size() ? v[i].first + ":" + std::to_string(v[i].second) : "(nothing)";
}
// The 676 words in a scrambled order: round r writes every word that occurs more than r times.
static std::string harness_many_text() {
    std::string text;
    for (int round = 0; round < 4; round++)
        for (int k = 0; k < 676; k++) {
            int i = (k * 263) % 676;
            if (round < harness_count(i)) text += harness_word(i) + (k % 3 ? " " : ", ");
        }
    return text;
}
// 676 distinct words ("aa" .. "zz"; the word with alphabetical index i occurs 1 + (i * 7) % 4 times) in a scrambled
// order, so that many words share each count. Their order must be count descending, then alphabetical: the harness
// compares the whole result for n = 676 and the first 50 for n = 50.
static void harness_many() {
    const std::string text = harness_many_text();
    harness_vec all;
    for (int i = 0; i < 676; i++) all.push_back({harness_word(i), harness_count(i)});
    std::stable_sort(all.begin(), all.end(), [](const std::pair<std::string, int>& a, const std::pair<std::string, int>& b) {
        return a.second > b.second;
    });
    const std::size_t sizes[] = {676, 50};
    for (std::size_t n : sizes) {
        auto got = harness_call(text, n);
        harness_vec want(all.begin(), all.begin() + n);
        if (got == want) continue;
        auto diff = std::mismatch(got.begin(), got.end(), want.begin(), want.end());
        std::size_t i = diff.first - got.begin();
        std::fprintf(stderr, "top_words(text, %zu), where text has the 676 words \"aa\" .. \"zz\" (the word at alphabetical "
                     "index i, counting from 0, occurs 1 + (i * 7) %% 4 times) in a scrambled order, "
                     "starting %s: got %zu words, want %zu; the first difference is at position %zu: got %s, want %s\n",
                     n, harness_escaped(text).c_str(), got.size(), want.size(), i, harness_entry(got, i).c_str(),
                     harness_entry(want, i).c_str());
        harness_fails++;
    }
}
int main() {
    const std::string s = "The cat and the hat. THE end, cat!";
    harness_t(s, 3, {{"the", 3}, {"cat", 2}, {"and", 1}});
    harness_t(s, 10, {{"the", 3}, {"cat", 2}, {"and", 1}, {"end", 1}, {"hat", 1}});
    harness_t(s, 0, {});
    harness_t("", 5, {});
    harness_t("it's a1b a", 5, {{"a", 2}, {"b", 1}, {"it", 1}, {"s", 1}});
    harness_t("zeta Alpha alpha ZETA beta", 2, {{"alpha", 2}, {"zeta", 2}});
    // The characters between 'Z' and 'a' ([ \ ] ^ _ `) and non-ASCII bytes (UTF-8 for "é") aren't letters.
    harness_t("foo_bar foo [baz]^qux`", 5, {{"foo", 2}, {"bar", 1}, {"baz", 1}, {"qux", 1}});
    harness_t("caf\xc3\xa9 caf CAF\xc3\x89", 5, {{"caf", 3}});
    harness_t("123 !? 4.5", 3, {});
    harness_many();
    if (harness_fails) return 1;
    std::puts("harness: all checks passed");
}
