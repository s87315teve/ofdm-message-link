// Stand-in for the parts of {fmt} that the vendored OCUDU headers name.
// OCUDU formats only in assertions (compiled out here), fatal-error reports and
// to_string helpers this project never calls, so nothing here prints anything.

#pragma once

#include <cstddef>
#include <cstdio>

namespace fmt {

struct string_view {
    const char* text;
    constexpr string_view(const char* value) : text(value) {}
    constexpr std::size_t size() const { return text != nullptr && text[0] != '\0' ? 1 : 0; }
};

struct format_args {};

template <typename... Args>
constexpr format_args make_format_args(const Args&...) {
    return {};
}

template <typename... Args>
void print(std::FILE*, string_view, const Args&...) {}
inline void vprint(std::FILE*, string_view, format_args) {}
inline void vprintln(std::FILE*, string_view, format_args) {}

template <typename OutputIt, typename... Args>
OutputIt format_to(OutputIt out, string_view, const Args&...) {
    return out;
}

template <typename Range>
int join(const Range&, string_view) {
    return 0;
}

template <typename T, typename Char = char>
struct formatter {};

}  // namespace fmt
