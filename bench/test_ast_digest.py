# -*- coding: utf-8 -*-
"""bench/ast_digest.py 的离线自检（不调用网络）。

运行：python bench/test_ast_digest.py
"""

import hashlib
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from ast_digest import digest_reply  # noqa: E402

SAMPLE = """本轮改动要点：
1. 新增 `REGISTER <id> <host>` 协议与 Member 结构体。
2. handle_register 解析命令行并写入成员表。

```cpp
#include <string>
struct Member {
    std::string id;
    int port = 0;
};

bool handle_register(int fd, const std::string& line, std::string& reply) {
    if (line.empty()) { reply = "ERR bad register\\n"; return false; }
    reply = "OK REGISTERED " + line;
    return true;
}

class Worker {
public:
    void run() {
        while (true) { send("PING"); }
    }
private:
    int fd_ = -1;
};
```

```bash
g++ -std=c++17 -O2 -pthread dist.cpp -o dist
```
"""


def main() -> int:
    a = digest_reply(SAMPLE)
    b = digest_reply(SAMPLE)
    assert a == b, "digest_reply 必须逐字节确定"
    assert hashlib.sha256(a.encode("utf-8")).hexdigest() == \
        hashlib.sha256(b.encode("utf-8")).hexdigest()
    assert "改动要点" in a and "handle_register" in a
    assert "struct Member" in a and "int port = 0;" in a
    assert "省" in a and "return true;" not in a, "函数体应被省略"
    assert 'send("PING")' not in a
    assert '"OK REGISTERED "' in a, "协议字符串应进入关键字符串"
    assert "class Worker" in a
    assert "g++ -std=c++17" in a, "非 C++ 代码块应保留"
    assert digest_reply("") == ""
    # 纯散文（无代码块）不丢内容
    assert "只是说明" in digest_reply("只是说明")
    print("ast_digest self-check OK; sample digest %d chars / sha256=%s"
          % (len(a), hashlib.sha256(a.encode("utf-8")).hexdigest()[:16]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
