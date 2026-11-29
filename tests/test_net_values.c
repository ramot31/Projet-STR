#include <assert.h>
#include <stdint.h>
#include "net.h"

int main(void) {
    assert(kv_get_u64("flight=TU701,src_ts=1700000000000000123", "src_ts", 0)
           == UINT64_C(1700000000000000123));
    assert(kv_get_u64("src_ts=12x", "src_ts", 7) == 7);
    assert(kv_get_u64("src_ts=-1", "src_ts", 7) == 7);
    assert(kv_get_u64("src_ts=18446744073709551616", "src_ts", 7) == 7);
    return 0;
}
