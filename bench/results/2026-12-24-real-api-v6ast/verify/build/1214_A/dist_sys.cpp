// dss.cpp —— 最小分布式系统：coordinator + worker + client，单文件 C++17
#include <arpa/inet.h>
#include <netinet/in.h>
#include <sys/select.h>
#include <sys/socket.h>
#include <unistd.h>
#include <algorithm>
#include <atomic>
#include <cerrno>
#include <chrono>
#include <climits>
#include <csignal>
#include <cstdarg>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <deque>
#include <map>
#include <mutex>
#include <set>
#include <shared_mutex>
#include <sstream>
#include <string>
#include <thread>
#include <vector>

using Clock = std::chrono::steady_clock;
static const int PORT = 9000;
static const int HEARTBEAT_INTERVAL_SEC = 2;
static const int FAIL_THRESHOLD = 3;
static const int HEARTBEAT_TIMEOUT_SEC = HEARTBEAT_INTERVAL_SEC * FAIL_THRESHOLD;
static const int MAX_ATTEMPTS = 3;

// ---------------- 日志 ----------------
enum class LogLevel { DEBUG = 0, INFO = 1, WARN = 2, ERROR = 3 };
static LogLevel g_log_level = LogLevel::INFO;
static std::mutex g_log_mu;

static const char* level_str(LogLevel l) {
    switch (l) {
        case LogLevel::DEBUG: return "DEBUG";
        case LogLevel::INFO:  return "INFO";
        case LogLevel::WARN:  return "WARN";
        default:              return "ERROR";
    }
}

static void logf(LogLevel lv, const char* node, const char* fmt, ...) {
    if (lv < g_log_level) return;
    auto now = std::chrono::system_clock::now();
    auto ms = std::chrono::duration_cast<std::chrono::milliseconds>(
                  now.time_since_epoch()) % 1000;
    std::time_t t = std::chrono::system_clock::to_time_t(now);
    char ts[32];
    std::strftime(ts, sizeof(ts), "%H:%M:%S", std::localtime(&t));
    char buf[1024];
    va_list ap;
    va_start(ap, fmt);
    std::vsnprintf(buf, sizeof(buf), fmt, ap);
    va_end(ap);
    std::lock_guard<std::mutex> lk(g_log_mu);
    FILE* out = (lv >= LogLevel::INFO) ? stderr : stdout;
    std::fprintf(out, "[%s.%03ld][%s][%s] %s\n", ts, (long)ms.count(),
                 level_str(lv), node, buf);
    std::fflush(out);
}

static void init_log_level() {
    const char* e = std::getenv("LOG_LEVEL");
    if (!e) return;
    std::string s(e);
    if (s == "DEBUG") g_log_level = LogLevel::DEBUG;
    else if (s == "WARN") g_log_level = LogLevel::WARN;
    else if (s == "ERROR") g_log_level = LogLevel::ERROR;
}

// ---------------- 网络基础 ----------------
static int listen_on(int port) {
    int fd = ::socket(AF_INET, SOCK_STREAM, 0);
    int on = 1;
    ::setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &on, sizeof(on));
    sockaddr_in a{};
    a.sin_family = AF_INET;
    a.sin_port = htons(port);
    a.sin_addr.s_addr = htonl(INADDR_ANY);
    if (::bind(fd, (sockaddr*)&a, sizeof(a)) < 0) {
        logf(LogLevel::ERROR, "net", "bind port %d failed: %s", port, strerror(errno));
        ::close(fd);
        std::exit(1);
    }
    if (::listen(fd, 16) < 0) {
        logf(LogLevel::ERROR, "net", "listen port %d failed: %s", port, strerror(errno));
        ::close(fd);
        std::exit(1);
    }
    return fd;
}

static int connect_to(int port) {
    int fd = ::socket(AF_INET, SOCK_STREAM, 0);
    sockaddr_in a{};
    a.sin_family = AF_INET;
    a.sin_port = htons(port);
    a.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    if (::connect(fd, (sockaddr*)&a, sizeof(a)) < 0) {
        logf(LogLevel::ERROR, "net", "connect 127.0.0.1:%d failed: %s",
             port, strerror(errno));
        ::close(fd);
        std::exit(1);
    }
    return fd;
}

static void send_line(int fd, const std::string& s) {
    std::string line = s + "\n";
    ::send(fd, line.data(), line.size(), 0);
}

static std::string recv_line(int fd) {
    std::string out;
    char c;
    while (true) {
        ssize_t n = ::recv(fd, &c, 1, 0);
        if (n == 0) return out;
        if (n < 0) {
            if (errno == EINTR) continue;
            return out;
        }
        if (c == '\n') break;
        out.push_back(c);
    }
    return out;
}

// ---------------- 协议 ----------------
struct Msg {
    std::string type;
    long req_id = 0;
    std::vector<std::string> fields;
};

static std::vector<std::string> split(const std::string& s) {
    std::vector<std::string> out;
    size_t i = 0;
    while (i < s.size()) {
        size_t j = s.find(' ', i);
        if (j == std::string::npos) j = s.size();
        if (j > i) out.push_back(s.substr(i, j - i));
        i = j + 1;
    }
    return out;
}

static std::string encode(const Msg& m) {
    std::string s = m.type + " " + std::to_string(m.req_id);
    for (auto& f : m.fields) s += " " + f;
    return s;
}

static Msg decode(const std::string& line) {
    Msg m;
    auto tok = split(line);
    if (tok.size() < 2) { m.type = "BAD"; return m; }
    m.type = tok[0];
    try {
        m.req_id = std::stol(tok[1]);
    } catch (...) {
        m.type = "BAD";
        return m;
    }
    for (size_t i = 2; i < tok.size(); ++i) m.fields.push_back(tok[i]);
    return m;
}

static void send_msg(int fd, const Msg& m) { send_line(fd, encode(m)); }
static Msg recv_msg(int fd) { return decode(recv_line(fd)); }

// ---------------- 共享状态 ----------------
static std::shared_mutex g_mu;
using WLock = std::unique_lock<std::shared_mutex>;
using RLock = std::shared_lock<std::shared_mutex>;

static std::atomic<long> g_req{0};
static long next_req() { return g_req.fetch_add(1) + 1; }
static std::atomic<int> g_done{0};
static std::atomic<int> g_total_tasks{0};
static std::atomic<bool> g_stop{false};

enum class State { ALIVE, FAILED };
struct Member {
    std::string id, addr;
    Clock::time_point last_seen;
    State state = State::ALIVE;
};

enum class TaskState { PENDING, RUNNING, DONE, FAILED };
static const char* state_str(TaskState s) {
    switch (s) {
        case TaskState::PENDING: return "PENDING";
        case TaskState::RUNNING: return "RUNNING";
        case TaskState::DONE:    return "DONE";
        default:                 return "FAILED";
    }
}

struct Task { std::string id, cmd; };
struct Pending { int fd; Task task; };
struct TaskRecord {
    std::string id, cmd, result, worker;
    TaskState state = TaskState::PENDING;
    int attempts = 0;
};

static std::map<std::string, Member> members;
static std::map<int, std::string> fd2id;
static std::vector<int> workers;
static std::map<int, int> worker_load;
static size_t rr_cursor = 0;
static std::deque<Task> task_queue;
static std::map<long, Pending> pending;
static std::map<std::string, TaskRecord> task_table;
static std::set<std::string> finished;

static void send_msg_locked(int fd, const Msg& m) { send_msg(fd, m); }

static int pick_worker(const std::vector<int>& ws) {
    if (ws.empty()) return -1;
    int best = -1, best_load = INT_MAX;
    size_t n = ws.size();
    for (size_t k = 0; k < n; ++k) {
        int w = ws[(rr_cursor + k) % n];
        int load = worker_load.count(w) ? worker_load[w] : 0;
        if (load < best_load) { best_load = load; best = w; }
    }
    rr_cursor = (rr_cursor + 1) % n;
    return best;
}

static void dispatch_locked() {
    while (!task_queue.empty() && !workers.empty()) {
        int w = pick_worker(workers);
        if (w < 0) break;
        Task t = task_queue.front();
        task_queue.pop_front();
        long rid = next_req();
        send_msg_locked(w, {"TASK", rid, {t.id, t.cmd}});
        pending[rid] = {w, t};
        worker_load[w] = (worker_load.count(w) ? worker_load[w] : 0) + 1;
        auto& rec = task_table[t.id];
        rec.state = TaskState::RUNNING;
        rec.worker = fd2id.count(w) ? fd2id[w] : "?";
        ++rec.attempts;
        logf(LogLevel::INFO, "coord", "TASK req=%ld id=%s -> %s (load=%d attempt=%d)",
             rid, t.id.c_str(), rec.worker.c_str(), worker_load[w], rec.attempts);
    }
}

static void fail_member_locked(const std::string& nid) {
    auto it = members.find(nid);
    if (it == members.end()) return;
    it->second.state = State::FAILED;
    logf(LogLevel::WARN, "coord", "member %s marked FAILED", nid.c_str());
    int dead_fd = -1;
    for (auto& kv : fd2id) {
        if (kv.second == nid) { dead_fd = kv.first; break; }
    }
    if (dead_fd >= 0) {
        for (auto pit = pending.begin(); pit != pending.end(); ) {
            if (pit->second.fd == dead_fd) {
                auto& rec = task_table[pit->second.task.id];
                rec.worker.clear();
                ++rec.attempts;
                if (rec.attempts >= MAX_ATTEMPTS) {
                    rec.state = TaskState::FAILED;
                    rec.result = "max_attempts_exceeded";
                    logf(LogLevel::WARN, "coord", "task %s FAILED after %d attempts",
                         rec.id.c_str(), rec.attempts);
                    if (finished.insert(rec.id).second) ++g_done;
                } else {
                    rec.state = TaskState::PENDING;
                    task_queue.push_front(pit->second.task);
                    logf(LogLevel::WARN, "coord",
                         "requeue task %s (attempt %d/%d) from failed %s",
                         rec.id.c_str(), rec.attempts, MAX_ATTEMPTS, nid.c_str());
                }
                pit = pending.erase(pit);
            } else {
                ++pit;
            }
        }
        worker_load.erase(dead_fd);
        for (size_t k = 0; k < workers.size(); ++k) {
            if (workers[k] == dead_fd) {
                workers.erase(workers.begin() + k);
                break;
            }
        }
        fd2id.erase(dead_fd);
        ::close(dead_fd);
    }
    members.erase(nid);
    logf(LogLevel::INFO, "coord", "member %s removed", nid.c_str());
    dispatch_locked();
}

static void print_members() {
    RLock lk(g_mu);
    auto now = Clock::now();
    logf(LogLevel::INFO, "coord", "online members (%zu):", members.size());
    for (auto& kv : members) {
        auto age = std::chrono::duration_cast<std::chrono::seconds>(
                       now - kv.second.last_seen).count();
        logf(LogLevel::INFO, "coord", "  - %s @ %s [%s] (%lds ago)",
             kv.second.id.c_str(), kv.second.addr.c_str(),
             kv.second.state == State::ALIVE ? "ALIVE" : "FAILED", (long)age);
    }
}

// ---------------- coordinator ----------------
static void worker_thread(int w) {
    while (!g_stop) {
        Msg m = recv_msg(w);
        if (m.type.empty()) break;
        if (m.type == "BAD") {
            WLock lk(g_mu);
            send_msg_locked(w, {"ERROR", 0, {"bad_msg"}});
            break;
        }
        WLock lk(g_mu);
        if (fd2id.count(w)) members[fd2id[w]].last_seen = Clock::now();
        if (m.type == "HEARTBEAT") {
            send_msg_locked(w, {"HEARTBEAT_ACK", m.req_id, {}});
        } else if (m.type == "RESULT" && m.fields.size() == 2) {
            auto& rec = task_table[m.fields[0]];
            rec.state = TaskState::DONE;
            rec.result = m.fields[1];
            pending.erase(m.req_id);
            if (worker_load.count(w) && worker_load[w] > 0) --worker_load[w];
            if (finished.insert(m.fields[0]).second) ++g_done;
            logf(LogLevel::INFO, "coord", "RESULT req=%ld id=%s val=%s",
                 m.req_id, m.fields[0].c_str(), m.fields[1].c_str());
            dispatch_locked();
        } else if (m.type == "SUBMIT" && m.fields.size() == 1) {
            if (m.fields[0].empty()) {
                send_msg_locked(w, {"ERROR", m.req_id, {"empty_cmd"}});
            } else {
                std::string tid = "c" + std::to_string(next_req());
                task_queue.push_back({tid, m.fields[0]});
                task_table[tid] = {tid, m.fields[0], "", "", TaskState::PENDING, 0};
                ++g_total_tasks;
                send_msg_locked(w, {"SUBMITTED", m.req_id, {tid}});
                dispatch_locked();
            }
        } else if (m.type == "QUERY" && m.fields.size() == 1) {
            const std::string& q = m.fields[0];
            if (q == "*") {
                for (auto& kv : task_table) {
                    auto& r = kv.second;
                    send_msg_locked(w, {"QUERY_RESULT", m.req_id,
                                        {r.id, state_str(r.state), r.result}});
                }
            } else {
                auto it = task_table.find(q);
                if (it == task_table.end())
                    send_msg_locked(w, {"ERROR", m.req_id, {"unknown_task"}});
                else
                    send_msg_locked(w, {"QUERY_RESULT", m.req_id,
                                        {it->second.id, state_str(it->second.state),
                                         it->second.result}});
            }
        } else if (m.type == "PING") {
            send_msg_locked(w, {"PONG", m.req_id, {}});
        } else {
            send_msg_locked(w, {"ERROR", m.req_id, {"unknown_type"}});
        }
    }
    {
        WLock lk(g_mu);
        if (fd2id.count(w)) fail_member_locked(fd2id[w]);
    }
}

static void monitor_thread() {
    while (!g_stop) {
        std::this_thread::sleep_for(std::chrono::seconds(1));
        std::vector<std::string> to_fail;
        {
            RLock lk(g_mu);
            auto now = Clock::now();
            for (auto& kv : members) {
                auto age = std::chrono::duration_cast<std::chrono::seconds>(
                               now - kv.second.last_seen).count();
                if (age >= HEARTBEAT_TIMEOUT_SEC) to_fail.push_back(kv.first);
            }
        }
        if (!to_fail.empty()) {
            WLock lk(g_mu);
            for (auto& nid : to_fail) fail_member_locked(nid);
        }
        print_members();
    }
}

static void on_signal(int) { g_stop = true; }

static void install_signals() {
    struct sigaction sa{};
    sa.sa_handler = on_signal;
    sigemptyset(&sa.sa_mask);
    ::sigaction(SIGINT, &sa, nullptr);
    ::sigaction(SIGTERM, &sa, nullptr);
    ::signal(SIGPIPE, SIG_IGN);
}

static void shutdown_all() {
    std::vector<int> fds;
    {
        WLock lk(g_mu);
        fds = workers;
        for (int w : fds) send_msg_locked(w, {"SHUTDOWN", next_req(), {}});
    }
    std::this_thread::sleep_for(std::chrono::milliseconds(300));
    {
        WLock lk(g_mu);
        for (int w : fds) ::close(w);
        workers.clear();
        fd2id.clear();
        worker_load.clear();
        members.clear();
        pending.clear();
    }
    logf(LogLevel::INFO, "coord", "shutdown complete, %zu workers closed", fds.size());
}

static void run_coordinator(int num_tasks) {
    install_signals();
    int lfd = listen_on(PORT);
    for (int i = 0; i < num_tasks; ++i) {
        int ms = 200 + (i % 3) * 150;
        std::string id = "t" + std::to_string(i);
        std::string cmd = "sleep " + std::to_string(ms);
        task_queue.push_back({id, cmd});
        task_table[id] = {id, cmd, "", "", TaskState::PENDING, 0};
    }
    g_total_tasks = num_tasks;
    std::thread mon(monitor_thread);

    while (!g_stop && g_done < g_total_tasks) {
        fd_set rfds;
        FD_ZERO(&rfds);
        FD_SET(lfd, &rfds);
        timeval tv{1, 0};
        int n = ::select(lfd + 1, &rfds, nullptr, nullptr, &tv);
        if (n <= 0) continue;
        int cfd = ::accept(lfd, nullptr, nullptr);
        if (cfd < 0) continue;
        Msg m = recv_msg(cfd);
        if (m.type == "REGISTER" && m.fields.size() == 2) {
            WLock lk(g_mu);
            members[m.fields[0]] = {m.fields[0], m.fields[1], Clock::now(), State::ALIVE};
            fd2id[cfd] = m.fields[0];
            workers.push_back(cfd);
            send_msg_locked(cfd, {"REGISTERED", m.req_id, {m.fields[0]}});
            logf(LogLevel::INFO, "coord", "registered %s @ %s",
                 m.fields[0].c_str(), m.fields[1].c_str());
            dispatch_locked();
            std::thread(worker_thread, cfd).detach();
        } else if (m.type == "SUBMIT" || m.type == "QUERY") {
            std::thread([cfd, m]() {
                if (m.type == "SUBMIT") {
                    std::string tid;
                    {
                        WLock lk(g_mu);
                        tid = "c" + std::to_string(next_req());
                        task_queue.push_back({tid, m.fields[0]});
                        task_table[tid] = {tid, m.fields[0], "", "", TaskState::PENDING, 0};
                        ++g_total_tasks;
                        send_msg_locked(cfd, {"SUBMITTED", m.req_id, {tid}});
                        dispatch_locked();
                    }
                    for (int i = 0; i < 300; ++i) {
                        std::this_thread::sleep_for(std::chrono::milliseconds(100));
                        WLock lk(g_mu);
                        auto it = task_table.find(tid);
                        if (it != task_table.end() &&
                            (it->second.state == TaskState::DONE ||
                             it->second.state == TaskState::FAILED)) {
                            send_msg_locked(cfd, {"QUERY_RESULT", m.req_id,
                                                  {tid, state_str(it->second.state),
                                                   it->second.result}});
                            break;
                        }
                    }
                } else {
                    WLock lk(g_mu);
                    const std::string& q = m.fields[0];
                    if (q == "*") {
                        for (auto& kv : task_table) {
                            auto& r = kv.second;
                            send_msg_locked(cfd, {"QUERY_RESULT", m.req_id,
                                                  {r.id, state_str(r.state), r.result}});
                        }
                    } else {
                        auto it = task_table.find(q);
                        if (it == task_table.end())
                            send_msg_locked(cfd, {"ERROR", m.req_id, {"unknown_task"}});
                        else
                            send_msg_locked(cfd, {"QUERY_RESULT", m.req_id,
                                                  {it->second.id, state_str(it->second.state),
                                                   it->second.result}});
                    }
                }
                ::close(cfd);
            }).detach();
        } else {
            send_msg(cfd, {"ERROR", m.req_id, {"bad_register"}});
            ::close(cfd);
        }
    }
    g_stop = true;
    mon.join();
    shutdown_all();
    ::close(lfd);
    logf(LogLevel::INFO, "coord", "exit (done=%d/%d)", g_done.load(), g_total_tasks.load());
}

// ---------------- worker ----------------
static std::string execute_task(const std::string& cmd) {
    std::istringstream iss(cmd);
    std::string op;
    iss >> op;
    if (op == "sleep") {
        int ms = 0;
        iss >> ms;
        if (ms > 0) std::this_thread::sleep_for(std::chrono::milliseconds(ms));
        return "slept_" + std::to_string(ms) + "ms";
    }
    if (op == "echo") {
        std::string rest;
        std::getline(iss, rest);
        if (!rest.empty() && rest[0] == ' ') rest.erase(0, 1);
        return rest;
    }
    return "len=" + std::to_string(cmd.size());
}

static void run_worker(int id, int fail_after, int slow_ms) {
    char node[32];
    std::snprintf(node, sizeof(node), "worker-%d", id);
    int my_port = 9100 + id;
    int lfd = listen_on(my_port);
    int fd = connect_to(PORT);
    std::string nid = "worker-" + std::to_string(id);
    std::string addr = "127.0.0.1:" + std::to_string(my_port);
    send_msg(fd, {"REGISTER", next_req(), {nid, addr}});
    Msg ack = recv_msg(fd);
    logf(LogLevel::INFO, node, "registered (%s)", ack.type.c_str());

    int executed = 0;
    auto last_hb = Clock::now();
    while (true) {
        fd_set rfds;
        FD_ZERO(&rfds);
        FD_SET(fd, &rfds);
        timeval tv{1, 0};
        int n = ::select(fd + 1, &rfds, nullptr, nullptr, &tv);
        if (n < 0) {
            if (errno == EINTR) continue;
            break;
        }
        auto now = Clock::now();
        if (std::chrono::duration_cast<std::chrono::seconds>(now - last_hb).count() >= 2) {
            send_msg(fd, {"HEARTBEAT", next_req(), {}});
            last_hb = now;
        }
        if (n == 0) continue;
        Msg m = recv_msg(fd);
        if (m.type.empty()) break;
        if (m.type == "TASK" && m.fields.size() == 2) {
            const std::string& tid = m.fields[0];
            const std::string& cmd = m.fields[1];
            if (slow_ms > 0)
                std::this_thread::sleep_for(std::chrono::milliseconds(slow_ms));
            std::string result = execute_task(cmd);
            logf(LogLevel::INFO, node, "TASK req=%ld id=%s -> %s",
                 m.req_id, tid.c_str(), result.c_str());
            send_msg(fd, {"RESULT", m.req_id, {tid, result}});
            if (fail_after > 0 && ++executed >= fail_after) {
                logf(LogLevel::WARN, node, "injecting crash after %d tasks", executed);
                ::_exit(1);
            }
        } else if (m.type == "SHUTDOWN") {
            send_msg(fd, {"BYE", m.req_id, {}});
            logf(LogLevel::INFO, node, "received SHUTDOWN, exiting");
            break;
        } else if (m.type == "HEARTBEAT_ACK") {
            // 心跳确认，静默处理
        } else if (m.type == "PING") {
            send_msg(fd, {"PONG", m.req_id, {}});
        } else {
            send_msg(fd, {"ERROR", m.req_id, {"unknown_type"}});
        }
    }
    ::close(fd);
    ::close(lfd);
}

// ---------------- client ----------------
static void run_client(const std::string& sub, const std::string& arg) {
    int fd = connect_to(PORT);
    if (sub == "submit") {
        send_msg(fd, {"SUBMIT", next_req(), {arg}});
        Msg ack = recv_msg(fd);
        if (ack.type != "SUBMITTED") {
            logf(LogLevel::ERROR, "client", "submit failed: %s", ack.type.c_str());
            ::close(fd);
            std::exit(2);
        }
        std::string tid = ack.fields[0];
        logf(LogLevel::INFO, "client", "submitted task_id=%s, waiting...", tid.c_str());
        Msg r = recv_msg(fd);
        if (r.type == "QUERY_RESULT" && r.fields.size() >= 3)
            logf(LogLevel::INFO, "client", "task %s state=%s result=%s",
                 r.fields[0].c_str(), r.fields[1].c_str(), r.fields[2].c_str());
        else if (r.type == "ERROR")
            logf(LogLevel::ERROR, "client", "request failed: %s",
                 r.fields.empty() ? "unknown" : r.fields[0].c_str());
        else
            logf(LogLevel::ERROR, "client", "unexpected response: %s", r.type.c_str());
    } else if (sub == "query") {
        send_msg(fd, {"QUERY", next_req(), {arg}});
        while (true) {
            Msg r = recv_msg(fd);
            if (r.type.empty()) break;
            if (r.type == "QUERY_RESULT" && r.fields.size() >= 3)
                logf(LogLevel::INFO, "client", "task %s state=%s result=%s",
                     r.fields[0].c_str(), r.fields[1].c_str(), r.fields[2].c_str());
            else if (r.type == "ERROR") {
                logf(LogLevel::ERROR, "client", "request failed: %s",
                     r.fields.empty() ? "unknown" : r.fields[0].c_str());
                ::close(fd);
                std::exit(2);
            }
            if (arg != "*") break;
        }
    } else if (sub == "list") {
        send_msg(fd, {"QUERY", next_req(), {"*"}});
        while (true) {
            Msg r = recv_msg(fd);
            if (r.type.empty()) break;
            if (r.type == "QUERY_RESULT" && r.fields.size() >= 3)
                logf(LogLevel::INFO, "client", "task %s state=%s result=%s",
                     r.fields[0].c_str(), r.fields[1].c_str(), r.fields[2].c_str());
        }
    } else {
        logf(LogLevel::ERROR, "client", "unknown subcommand: %s", sub.c_str());
    }
    ::close(fd);
}

// ---------------- main ----------------
int main(int argc, char** argv) {
    init_log_level();
    if (argc < 2) {
        std::printf("usage: %s coord [n] | worker <id> [--fail-after N] [--slow MS] | "
                    "client <submit|query|list> [arg]\n", argv[0]);
        return 1;
    }
    std::string role = argv[1];
    if (role == "coord") {
        run_coordinator(argc > 2 ? atoi(argv[2]) : 4);
    } else if (role == "worker") {
        int id = argc > 2 ? atoi(argv[2]) : 0;
        int fail_after = 0, slow_ms = 0;
        for (int i = 3; i + 1 < argc; i += 2) {
            std::string k = argv[i];
            if (k == "--fail-after") fail_after = atoi(argv[i + 1]);
            else if (k == "--slow") slow_ms = atoi(argv[i + 1]);
        }
        run_worker(id, fail_after, slow_ms);
    } else if (role == "client") {
        std::string sub = argc > 2 ? argv[2] : "list";
        std::string arg = argc > 3 ? argv[3] : "*";
        run_client(sub, arg);
    } else {
        std::printf("unknown role: %s\n", role.c_str());
        return 1;
    }
    return 0;
}
