// dist_sys.cpp —— 最小分布式任务系统（C++17，仅标准库 + POSIX socket）
#include <arpa/inet.h>
#include <netinet/in.h>
#include <poll.h>
#include <sys/socket.h>
#include <unistd.h>

#include <atomic>
#include <cctype>
#include <cerrno>
#include <chrono>
#include <csignal>
#include <cstdio>
#include <cstring>
#include <ctime>
#include <deque>
#include <iostream>
#include <map>
#include <memory>
#include <mutex>
#include <sstream>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

using Clock = std::chrono::steady_clock;

static constexpr const char* VERSION = "0.20";
static constexpr int HEARTBEAT_INTERVAL_MS = 2000;
static constexpr int FAIL_THRESHOLD = 3;
static constexpr int MAX_ATTEMPTS = 3;

static std::atomic<bool> g_stop{false};
static std::mutex g_log_mu;

// ---------------- 日志 ----------------
static void log_line(const char* level, const std::string& node, const std::string& msg) {
    auto now = std::chrono::system_clock::now();
    auto ms = std::chrono::duration_cast<std::chrono::milliseconds>(now.time_since_epoch()) % 1000;
    std::time_t t = std::chrono::system_clock::to_time_t(now);
    std::tm tm{};
    localtime_r(&t, &tm);
    char ts[32];
    std::snprintf(ts, sizeof(ts), "%02d:%02d:%02d.%03d", tm.tm_hour, tm.tm_min, tm.tm_sec, (int)ms.count());
    std::lock_guard<std::mutex> lk(g_log_mu);
    std::fprintf(stderr, "[%s][%s][%s] %s\n", ts, level, node.c_str(), msg.c_str());
    std::fflush(stderr);
}
static void log_info(const std::string& n, const std::string& m)  { log_line("INFO", n, m); }
static void log_warn(const std::string& n, const std::string& m)  { log_line("WARN", n, m); }
static void log_error(const std::string& n, const std::string& m) { log_line("ERROR", n, m); }

// ---------------- 错误码 ----------------
enum class ErrCode { OK, PORT_IN_USE, CONNECT_FAILED, BAD_MSG, UNKNOWN_TASK, TIMEOUT, IO_ERROR };
static const char* err_str(ErrCode e) {
    switch (e) {
        case ErrCode::OK: return "ok";
        case ErrCode::PORT_IN_USE: return "port_in_use";
        case ErrCode::CONNECT_FAILED: return "connect_failed";
        case ErrCode::BAD_MSG: return "bad_msg";
        case ErrCode::UNKNOWN_TASK: return "unknown_task";
        case ErrCode::TIMEOUT: return "timeout";
        default: return "io_error";
    }
}

static bool try_stoi(const std::string& s, int& out) {
    if (s.empty()) return false;
    try { size_t pos = 0; int v = std::stoi(s, &pos); if (pos != s.size()) return false; out = v; return true; }
    catch (...) { return false; }
}
static bool try_stoll(const std::string& s, long long& out) {
    if (s.empty()) return false;
    try { size_t pos = 0; long long v = std::stoll(s, &pos); if (pos != s.size()) return false; out = v; return true; }
    catch (...) { return false; }
}

// ---------------- 协议 ----------------
struct Msg {
    std::string type;
    long long req_id = 0;
    std::vector<std::string> fields;
};

static std::string encode(const Msg& m) {
    std::string s = m.type + " " + std::to_string(m.req_id);
    for (auto& f : m.fields) s += " " + f;
    s += "\n";
    return s;
}

static bool is_known_type(const std::string& t) {
    static const char* k[] = {"REGISTER","REGISTER_OK","TASK","RESULT","PING","PONG","BYE",
                              "QUERY","STATUS","SUBMIT","SUBMIT_OK","INJECT","INJECT_OK","ERROR","HELLO"};
    for (auto* x : k) if (t == x) return true;
    return false;
}

static bool decode(const std::string& line, Msg& out, std::string* why = nullptr) {
    std::istringstream iss(line);
    std::vector<std::string> tok;
    std::string w;
    while (iss >> w) tok.push_back(w);
    if (tok.empty()) { if (why) *why = "empty_line"; return false; }
    out = Msg{};
    out.type = tok[0];
    if (!is_known_type(out.type)) { if (why) *why = "unknown_type"; return false; }
    if (tok.size() >= 2) {
        long long rid = 0;
        if (try_stoll(tok[1], rid)) { out.req_id = rid; for (size_t i = 2; i < tok.size(); ++i) out.fields.push_back(tok[i]); }
        else { out.req_id = 0; for (size_t i = 1; i < tok.size(); ++i) out.fields.push_back(tok[i]); }
    }
    return true;
}

// ---------------- socket 基础 ----------------
static int bind_listen(int port, ErrCode& err) {
    int fd = ::socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) { err = ErrCode::IO_ERROR; return -1; }
    int one = 1;
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
    sockaddr_in addr{};
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_ANY);
    addr.sin_port = htons((uint16_t)port);
    if (::bind(fd, (sockaddr*)&addr, sizeof(addr)) < 0) {
        err = (errno == EADDRINUSE) ? ErrCode::PORT_IN_USE : ErrCode::IO_ERROR;
        ::close(fd); return -1;
    }
    if (::listen(fd, 64) < 0) { err = ErrCode::IO_ERROR; ::close(fd); return -1; }
    err = ErrCode::OK;
    return fd;
}

static int connect_with_retry(const char* ip, int port, int retries, ErrCode& err) {
    for (int i = 0; i <= retries; ++i) {
        int fd = ::socket(AF_INET, SOCK_STREAM, 0);
        if (fd < 0) { err = ErrCode::IO_ERROR; return -1; }
        sockaddr_in addr{};
        addr.sin_family = AF_INET;
        addr.sin_port = htons((uint16_t)port);
        inet_pton(AF_INET, ip, &addr.sin_addr);
        if (::connect(fd, (sockaddr*)&addr, sizeof(addr)) == 0) { err = ErrCode::OK; return fd; }
        ::close(fd);
        err = ErrCode::CONNECT_FAILED;
        if (i < retries) std::this_thread::sleep_for(std::chrono::milliseconds(200));
    }
    return -1;
}

static bool send_line(int fd, const std::string& s) {
    size_t off = 0;
    while (off < s.size()) {
        ssize_t n = ::send(fd, s.data() + off, s.size() - off, MSG_NOSIGNAL);
        if (n <= 0) return false;
        off += (size_t)n;
    }
    return true;
}

static bool recv_line(int fd, std::string& out) {
    out.clear();
    char c;
    while (true) {
        ssize_t n = ::recv(fd, &c, 1, 0);
        if (n <= 0) return false;
        if (c == '\n') return true;
        out.push_back(c);
    }
}

// ---------------- 连接封装 ----------------
struct Conn {
    int fd = -1;
    std::mutex send_mu;
    std::atomic<bool> closed{false};
};

static bool send_msg(Conn& c, const Msg& m) {
    if (c.closed.load()) return false;
    std::lock_guard<std::mutex> lk(c.send_mu);
    if (c.closed.load()) return false;
    return send_line(c.fd, encode(m));
}

static bool recv_msg(int fd, Msg& out, int timeout_ms = 200) {
    pollfd pfd{fd, POLLIN, 0};
    int r = ::poll(&pfd, 1, timeout_ms);
    if (r <= 0) return false;
    std::string line;
    if (!recv_line(fd, line)) return false;
    std::string why;
    if (!decode(line, out, &why)) { out = Msg{"ERROR", 0, {why}}; return true; }
    return true;
}

// ---------------- 任务 ----------------
enum class TaskStatus { PENDING, RUNNING, DONE, FAILED };
static const char* status_str(TaskStatus s) {
    switch (s) {
        case TaskStatus::PENDING: return "pending";
        case TaskStatus::RUNNING: return "running";
        case TaskStatus::DONE: return "done";
        default: return "failed";
    }
}

struct Task {
    int task_id = 0;
    std::string cmd;
    long long req_id = 0;
    TaskStatus state = TaskStatus::PENDING;
    std::string result;
    std::string worker_id;
    int attempts = 0;
    std::shared_ptr<Conn> client_conn;
};

struct Member {
    std::string node_id;
    std::string ip;
    int port = 0;
    int fd = -1;
    Clock::time_point last_seen = Clock::now();
    bool online = true;
    int fail_count = 0;
    bool alive = true;
    int inflight = 0;
    std::shared_ptr<Conn> conn;
};

// ---------------- Coordinator ----------------
struct Coordinator {
    std::mutex mu;
    std::map<std::string, Member> members;
    std::deque<Task> queue;
    std::map<long long, int> req_to_task;
    std::map<int, Task> tasks;
    int next_task_id = 1;
    std::atomic<int> done{0};
    int total_tasks = 0;
    std::thread hb_thread, st_thread;

    std::unique_lock<std::mutex> lock() { return std::unique_lock<std::mutex>(mu); }

    std::vector<Member> snapshot_members() {
        std::lock_guard<std::mutex> lk(mu);
        std::vector<Member> v;
        for (auto& kv : members) v.push_back(kv.second);
        return v;
    }
    std::vector<Task> snapshot_tasks() {
        std::lock_guard<std::mutex> lk(mu);
        std::vector<Task> v;
        for (auto& kv : tasks) v.push_back(kv.second);
        return v;
    }

    int enqueue_task(const std::string& cmd) {
        std::lock_guard<std::mutex> lk(mu);
        Task t;
        t.task_id = next_task_id++;
        t.cmd = cmd;
        t.state = TaskStatus::PENDING;
        tasks[t.task_id] = t;
        queue.push_back(t);
        return t.task_id;
    }

    bool take_task(Task& out) {
        std::lock_guard<std::mutex> lk(mu);
        if (queue.empty()) return false;
        out = queue.front();
        queue.pop_front();
        return true;
    }

    bool pick_worker(std::string& node_id, int& fd) {
        std::lock_guard<std::mutex> lk(mu);
        bool found = false;
        int best = 0;
        for (auto& kv : members) {
            auto& m = kv.second;
            if (!m.alive || !m.conn || m.conn->closed.load()) continue;
            if (!found || m.inflight < best || (m.inflight == best && kv.first < node_id)) {
                found = true; best = m.inflight; node_id = kv.first; fd = m.fd;
            }
        }
        if (found) members[node_id].inflight++;
        return found;
    }

    void touch_member(const std::string& node_id) {
        std::lock_guard<std::mutex> lk(mu);
        auto it = members.find(node_id);
        if (it != members.end()) { it->second.last_seen = Clock::now(); it->second.fail_count = 0; }
    }

    void complete_task(long long req_id, const std::string& val) {
        std::shared_ptr<Conn> cc;
        int tid = 0;
        {
            std::lock_guard<std::mutex> lk(mu);
            auto rit = req_to_task.find(req_id);
            if (rit == req_to_task.end()) { log_warn("coord", "unknown req_id=" + std::to_string(req_id)); return; }
            tid = rit->second;
            auto it = tasks.find(tid);
            if (it == tasks.end()) return;
            it->second.state = TaskStatus::DONE;
            it->second.result = val;
            if (!it->second.worker_id.empty()) {
                auto mit = members.find(it->second.worker_id);
                if (mit != members.end() && mit->second.inflight > 0) mit->second.inflight--;
            }
            cc = it->second.client_conn;
        }
        done++;
        log_info("coord", "result task=" + std::to_string(tid) + " val=" + val);
        if (cc && !cc->closed.load()) send_msg(*cc, Msg{"RESULT", req_id, {val}});
    }

    void fail_task(long long req_id, const std::string& reason) {
        int tid = 0, attempts = 0;
        {
            std::lock_guard<std::mutex> lk(mu);
            auto rit = req_to_task.find(req_id);
            if (rit == req_to_task.end()) return;
            tid = rit->second;
            auto it = tasks.find(tid);
            if (it == tasks.end()) return;
            if (!it->second.worker_id.empty()) {
                auto mit = members.find(it->second.worker_id);
                if (mit != members.end() && mit->second.inflight > 0) mit->second.inflight--;
            }
            it->second.attempts++;
            attempts = it->second.attempts;
            if (attempts >= MAX_ATTEMPTS) {
                it->second.state = TaskStatus::FAILED;
                log_error("coord", "task=" + std::to_string(tid) + " failed after " +
                          std::to_string(attempts) + " attempts (" + reason + ")");
                return;
            }
            it->second.state = TaskStatus::PENDING;
            it->second.req_id = 0;
            queue.push_front(it->second);
        }
        log_warn("coord", "requeue task=" + std::to_string(tid) + " attempt=" + std::to_string(attempts));
    }

    void remove_member(const std::string& node_id) {
        std::shared_ptr<Conn> conn;
        std::vector<long long> to_fail;
        {
            std::lock_guard<std::mutex> lk(mu);
            auto it = members.find(node_id);
            if (it == members.end()) return;
            conn = it->second.conn;
            for (auto& kv : tasks) {
                if (kv.second.state == TaskStatus::RUNNING && kv.second.worker_id == node_id)
                    to_fail.push_back(kv.second.req_id);
            }
            members.erase(it);
        }
        if (conn) { conn->closed.store(true); ::shutdown(conn->fd, SHUT_RDWR); }
        log_warn("coord", "member removed (failed): " + node_id);
        for (auto rid : to_fail) fail_task(rid, "worker " + node_id + " failed");
    }

    bool query_status(int task_id, Task& out) {
        std::lock_guard<std::mutex> lk(mu);
        auto it = tasks.find(task_id);
        if (it == tasks.end()) return false;
        out = it->second;
        return true;
    }

    bool all_done() {
        std::lock_guard<std::mutex> lk(mu);
        if (!queue.empty()) return false;
        for (auto& kv : tasks) if (kv.second.state == TaskStatus::RUNNING) return false;
        return true;
    }

    void dump_status() {
        auto snap = snapshot_tasks();
        std::string s = "task status:";
        for (auto& t : snap)
            s += " [" + std::to_string(t.task_id) + " " + status_str(t.state) + " req=" +
                 std::to_string(t.req_id) + " attempts=" + std::to_string(t.attempts) + "]";
        log_info("coord", s);
    }

    void heartbeat_loop() {
        while (!g_stop.load()) {
            for (int i = 0; i < HEARTBEAT_INTERVAL_MS / 100; ++i) {
                if (g_stop.load()) return;
                std::this_thread::sleep_for(std::chrono::milliseconds(100));
            }
            auto snap = snapshot_members();
            std::string s = "online nodes:";
            std::vector<std::string> dead;
            for (auto& m : snap) {
                auto idle = std::chrono::duration_cast<std::chrono::seconds>(Clock::now() - m.last_seen).count();
                s += " " + m.node_id + " " + m.ip + ":" + std::to_string(m.port) + ",idle=" + std::to_string(idle) + "s";
                if (idle * 1000 >= HEARTBEAT_INTERVAL_MS * FAIL_THRESHOLD) dead.push_back(m.node_id);
            }
            log_info("coord", s);
            for (auto& nid : dead) remove_member(nid);
        }
    }

    void status_loop() {
        while (!g_stop.load()) {
            for (int i = 0; i < 20; ++i) {
                if (g_stop.load()) return;
                std::this_thread::sleep_for(std::chrono::milliseconds(100));
            }
            dump_status();
        }
    }

    void inject_fault(const std::string& node_id, int delay_ms) {
        std::thread([this, node_id, delay_ms]() {
            std::this_thread::sleep_for(std::chrono::milliseconds(delay_ms));
            log_warn("coord", "fault injected: " + node_id);
            remove_member(node_id);
        }).detach();
    }

    void shutdown() {
        std::vector<std::shared_ptr<Conn>> conns;
        {
            std::lock_guard<std::mutex> lk(mu);
            for (auto& kv : members) if (kv.second.conn) conns.push_back(kv.second.conn);
            members.clear();
            queue.clear();
        }
        for (auto& c : conns) {
            if (!c->closed.load()) send_msg(*c, Msg{"BYE", 0, {}});
            c->closed.store(true);
            ::shutdown(c->fd, SHUT_RDWR);
        }
        log_info("coord", "shutdown complete");
    }

    void handle_worker(int fd) {
        auto conn = std::make_shared<Conn>();
        conn->fd = fd;
        std::string node_id;
        while (!g_stop.load() && !conn->closed.load()) {
            Msg msg;
            if (!recv_msg(fd, msg)) {
                if (conn->closed.load()) break;
                continue;
            }
            if (msg.type == "ERROR") {
                log_warn("coord", "bad message from fd=" + std::to_string(fd) + " reason=" +
                         (msg.fields.empty() ? "?" : msg.fields[0]));
                send_msg(*conn, Msg{"ERROR", 0, {err_str(ErrCode::BAD_MSG), "bad_line"}});
                continue;
            }
            if (msg.type == "REGISTER" || msg.type == "HELLO") {
                if (msg.fields.size() < 3) {
                    send_msg(*conn, Msg{"ERROR", msg.req_id, {err_str(ErrCode::BAD_MSG), "bad_register"}});
                    continue;
                }
                node_id = msg.fields[0];
                int p = 0; try_stoi(msg.fields[2], p);
                {
                    std::lock_guard<std::mutex> lk(mu);
                    Member m;
                    m.node_id = node_id; m.ip = msg.fields[1]; m.port = p; m.fd = fd;
                    m.last_seen = Clock::now(); m.alive = true; m.conn = conn;
                    members[node_id] = m;
                }
                send_msg(*conn, Msg{"REGISTER_OK", msg.req_id, {node_id}});
                log_info("coord", "member registered: " + node_id + " " + msg.fields[1] + ":" + std::to_string(p));
                continue;
            }
            if (!node_id.empty()) touch_member(node_id);
            if (msg.type == "PING") {
                send_msg(*conn, Msg{"PONG", msg.req_id, {}});
            } else if (msg.type == "RESULT") {
                std::string val = msg.fields.empty() ? "" : msg.fields[0];
                complete_task(msg.req_id, val);
            } else if (msg.type == "QUERY") {
                int tid = 0;
                if (msg.fields.empty() || !try_stoi(msg.fields[0], tid)) {
                    send_msg(*conn, Msg{"ERROR", msg.req_id, {err_str(ErrCode::BAD_MSG), "bad_task_id"}});
                    continue;
                }
                Task t;
                if (!query_status(tid, t)) {
                    send_msg(*conn, Msg{"ERROR", msg.req_id, {err_str(ErrCode::UNKNOWN_TASK), std::to_string(tid)}});
                    log_warn("coord", "query unknown task=" + std::to_string(tid));
                    continue;
                }
                send_msg(*conn, Msg{"STATUS", msg.req_id, {std::to_string(tid), status_str(t.state), t.cmd}});
            } else if (msg.type == "SUBMIT") {
                std::string cmd = msg.fields.empty() ? "" : msg.fields[0];
                int tid = enqueue_task(cmd);
                {
                    std::lock_guard<std::mutex> lk(mu);
                    auto it = tasks.find(tid);
                    if (it != tasks.end()) it->second.client_conn = conn;
                }
                send_msg(*conn, Msg{"SUBMIT_OK", msg.req_id, {std::to_string(tid)}});
                log_info("coord", "submit task=" + std::to_string(tid) + " cmd=" + cmd);
            } else if (msg.type == "INJECT") {
                std::string nid = msg.fields.size() > 0 ? msg.fields[0] : "";
                int delay = 0;
                if (nid.empty() || msg.fields.size() < 2 || !try_stoi(msg.fields[1], delay)) {
                    send_msg(*conn, Msg{"ERROR", msg.req_id, {err_str(ErrCode::BAD_MSG), "bad_inject"}});
                    continue;
                }
                send_msg(*conn, Msg{"INJECT_OK", msg.req_id, {nid}});
                inject_fault(nid, delay);
            } else if (msg.type == "BYE") {
                break;
            }
        }
        if (!node_id.empty()) remove_member(node_id);
        conn->closed.store(true);
        ::shutdown(fd, SHUT_RDWR);
        ::close(fd);
    }

    void dispatch_loop() {
        while (!g_stop.load()) {
            if (all_done()) break;
            Task t;
            if (!take_task(t)) { std::this_thread::sleep_for(std::chrono::milliseconds(50)); continue; }
            std::string wid; int fd = -1;
            if (!pick_worker(wid, fd)) {
                log_warn("coord", "no alive worker, abort dispatch");
                std::this_thread::sleep_for(std::chrono::milliseconds(100));
                continue;
            }
            long long rid = 0;
            std::shared_ptr<Conn> conn;
            {
                std::lock_guard<std::mutex> lk(mu);
                auto it = tasks.find(t.task_id);
                if (it == tasks.end()) continue;
                rid = ++it->second.req_id;
                it->second.state = TaskStatus::RUNNING;
                it->second.worker_id = wid;
                req_to_task[rid] = t.task_id;
                auto mit = members.find(wid);
                if (mit != members.end()) conn = mit->second.conn;
            }
            if (!conn || !send_msg(*conn, Msg{"TASK", rid, {t.cmd}})) {
                log_warn("coord", "send TASK failed, task=" + std::to_string(t.task_id));
                fail_task(rid, "send failed");
            }
        }
    }

    void run(int port, int tasks) {
        ErrCode err;
        int lfd = bind_listen(port, err);
        if (lfd < 0) { log_error("coord", std::string("bind failed: ") + err_str(err)); return; }
        log_info("coord", "listening on " + std::to_string(port) + ", tasks=" + std::to_string(tasks));
        for (int i = 1; i <= tasks; ++i) enqueue_task("payload-" + std::to_string(i));
        hb_thread = std::thread([this]() { heartbeat_loop(); });
        st_thread = std::thread([this]() { status_loop(); });
        std::thread disp([this]() { dispatch_loop(); });
        while (!g_stop.load()) {
            pollfd pfd{lfd, POLLIN, 0};
            int r = ::poll(&pfd, 1, 200);
            if (r > 0) {
                int cfd = ::accept(lfd, nullptr, nullptr);
                if (cfd >= 0) std::thread([this, cfd]() { handle_worker(cfd); }).detach();
            }
            if (all_done()) break;
        }
        g_stop.store(true);
        disp.join();
        shutdown();
        if (hb_thread.joinable()) hb_thread.join();
        if (st_thread.joinable()) st_thread.join();
        ::close(lfd);
    }
};

// ---------------- worker ----------------
static int parse_payload_num(const std::string& cmd) {
    size_t p = cmd.find('-');
    if (p == std::string::npos) return 0;
    int n = 0;
    return try_stoi(cmd.substr(p + 1), n) ? n : 0;
}

static std::string simulate_task(const std::string& cmd) {
    int n = parse_payload_num(cmd);
    int ms = n * 10; if (ms > 200) ms = 200; if (ms < 0) ms = 0;
    std::this_thread::sleep_for(std::chrono::milliseconds(ms));
    std::string r = "ok:" + cmd + ":" + std::to_string(n * n);
    for (auto& c : r) if (c == ' ') c = '_';
    return r;
}

static void worker_heartbeat(Conn& conn, std::atomic<bool>& stop) {
    long long rid = 1;
    while (!stop.load() && !g_stop.load()) {
        for (int i = 0; i < HEARTBEAT_INTERVAL_MS / 100; ++i) {
            if (stop.load() || g_stop.load()) return;
            std::this_thread::sleep_for(std::chrono::milliseconds(100));
        }
        if (!send_msg(conn, Msg{"PING", rid++, {}})) return;
    }
}

static void run_worker(const char* ip, int port, const std::string& wid, int listen_port) {
    ErrCode err;
    int lfd = bind_listen(listen_port, err);
    if (lfd < 0) { log_error(wid, std::string("listen failed: ") + err_str(err)); return; }
    int fd = connect_with_retry(ip, port, 10, err);
    if (fd < 0) { log_error(wid, "connect failed"); ::close(lfd); return; }
    Conn conn; conn.fd = fd;
    send_msg(conn, Msg{"REGISTER", 1, {wid, "127.0.0.1", std::to_string(listen_port)}});
    std::atomic<bool> stop{false};
    std::thread hb(worker_heartbeat, std::ref(conn), std::ref(stop));
    while (!g_stop.load() && !conn.closed.load()) {
        Msg msg;
        if (!recv_msg(fd, msg)) continue;
        if (msg.type == "TASK") {
            std::string cmd = msg.fields.empty() ? "" : msg.fields[0];
            std::string val = simulate_task(cmd);
            send_msg(conn, Msg{"RESULT", msg.req_id, {val}});
            log_info(wid, "task=" + cmd + " result=" + val);
        } else if (msg.type == "BYE") {
            break;
        }
    }
    stop.store(true);
    if (hb.joinable()) hb.join();
    conn.closed.store(true);
    ::shutdown(fd, SHUT_RDWR);
    ::close(fd);
    ::close(lfd);
    log_info(wid, "exit");
}

// ---------------- client ----------------
static void run_client(const char* ip, int port, const std::string& cmd, bool wait) {
    ErrCode err;
    int fd = connect_with_retry(ip, port, 5, err);
    if (fd < 0) { log_error("client", "connect failed"); return; }
    Conn conn; conn.fd = fd;
    long long rid = 1;
    if (!send_msg(conn, Msg{"SUBMIT", rid, {cmd}})) { log_error("client", "send SUBMIT failed"); ::close(fd); return; }
    int tid = -1;
    while (!g_stop.load()) {
        Msg msg;
        if (!recv_msg(fd, msg, 500)) continue;
        if (msg.type == "SUBMIT_OK") {
            try_stoi(msg.fields.empty() ? "" : msg.fields[0], tid);
            std::cout << "submitted task_id=" << tid << "\n";
            if (!wait) break;
        } else if (msg.type == "RESULT") {
            std::cout << "result task_id=" << tid << " val=" << (msg.fields.empty() ? "" : msg.fields[0]) << "\n";
            break;
        } else if (msg.type == "ERROR") {
            std::cout << "error: " << (msg.fields.empty() ? "?" : msg.fields[0]) << "\n";
            break;
        }
    }
    conn.closed.store(true);
    ::shutdown(fd, SHUT_RDWR);
    ::close(fd);
}

static void run_fault_inject(const char* ip, int port, const std::string& node_id, int delay_ms) {
    ErrCode err;
    int fd = connect_with_retry(ip, port, 5, err);
    if (fd < 0) { log_error("inject", "connect failed"); return; }
    Conn conn; conn.fd = fd;
    if (!send_msg(conn, Msg{"INJECT", 1, {node_id, std::to_string(delay_ms)}})) {
        log_error("inject", "send INJECT failed"); ::close(fd); return;
    }
    Msg msg;
    if (recv_msg(fd, msg, 2000) && msg.type == "INJECT_OK")
        std::cout << "fault scheduled: " << node_id << " after " << delay_ms << "ms\n";
    else
        std::cout << "no INJECT_OK\n";
    conn.closed.store(true);
    ::shutdown(fd, SHUT_RDWR);
    ::close(fd);
}

// ---------------- 信号与入口 ----------------
static void on_signal(int) { g_stop.store(true); }
static void install_signal_handlers() {
    std::signal(SIGINT, on_signal);
    std::signal(SIGTERM, on_signal);
}

static void print_usage(const char* prog) {
    std::cout << "dist_sys " << VERSION << " usage:\n"
              << "  " << prog << " coordinator <port> [tasks]\n"
              << "  " << prog << " worker <coord_port> <node_id> <listen_port>\n"
              << "  " << prog << " client <coord_port> <cmd> [--wait]\n"
              << "  " << prog << " fault_inject <coord_port> <node_id> <delay_ms>\n"
              << "  " << prog << " --version | -h\n"
              << "examples:\n"
              << "  " << prog << " coordinator 9000\n"
              << "  " << prog << " worker 9000 w1 9101\n"
              << "  " << prog << " client 9000 payload-5 --wait\n";
}

int main(int argc, char** argv) {
    install_signal_handlers();
    try {
        if (argc >= 2 && (std::string(argv[1]) == "--version" || std::string(argv[1]) == "-v")) {
            std::cout << "dist_sys " << VERSION << "\n"; return 0;
        }
        if (argc < 2 || std::string(argv[1]) == "-h" || std::string(argv[1]) == "--help") {
            print_usage(argv[0]); return argc < 2 ? 1 : 0;
        }
        std::string role = argv[1];
        if (role == "coordinator") {
            if (argc < 3) { print_usage(argv[0]); return 1; }
            int port = 0;
            if (!try_stoi(argv[2], port) || port <= 0 || port > 65535) {
                std::cerr << "invalid port: " << argv[2] << "\n"; return 1;
            }
            int tasks = 6;
            if (argc >= 4 && !try_stoi(argv[3], tasks)) { std::cerr << "invalid tasks\n"; return 1; }
            Coordinator c; c.run(port, tasks);
        } else if (role == "worker") {
            if (argc < 5) { print_usage(argv[0]); return 1; }
            int port = 0, lport = 0;
            if (!try_stoi(argv[2], port) || port <= 0 || port > 65535) { std::cerr << "invalid port\n"; return 1; }
            if (!try_stoi(argv[4], lport) || lport <= 0 || lport > 65535) { std::cerr << "invalid listen port\n"; return 1; }
            run_worker("127.0.0.1", port, argv[3], lport);
        } else if (role == "client") {
            if (argc < 4) { print_usage(argv[0]); return 1; }
            int port = 0;
            if (!try_stoi(argv[2], port) || port <= 0 || port > 65535) { std::cerr << "invalid port\n"; return 1; }
            bool wait = (argc >= 5 && std::string(argv[4]) == "--wait");
            run_client("127.0.0.1", port, argv[3], wait);
        } else if (role == "fault_inject") {
            if (argc < 5) { std::cerr << "usage: fault_inject <coord_port> <node_id> <delay_ms>\n"; return 1; }
            int port = 0, delay = 0;
            if (!try_stoi(argv[2], port) || port <= 0 || port > 65535) { std::cerr << "invalid port\n"; return 1; }
            if (!try_stoi(argv[4], delay)) { std::cerr << "bad delay_ms\n"; return 1; }
            run_fault_inject("127.0.0.1", port, argv[3], delay);
        } else {
            std::cerr << "unknown role: " << role << "\n"; print_usage(argv[0]); return 1;
        }
    } catch (const std::exception& e) {
        std::cerr << "fatal: " << e.what() << "\n"; return 1;
    }
    return 0;
}
