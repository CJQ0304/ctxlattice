CXX      ?= g++
CXXFLAGS ?= -std=c++17 -O2 -Wall -Wextra -pthread
TARGET   := dist_sys
SRC      := dist_sys.cpp

all: $(TARGET)

$(TARGET): $(SRC)
	$(CXX) $(CXXFLAGS) $(SRC) -o $(TARGET)

run: $(TARGET)
	./$(TARGET) coordinator 9000 & \
	sleep 0.5; \
	./$(TARGET) worker 9000 w1 9101 & \
	./$(TARGET) worker 9000 w2 9102 & \
	sleep 1; \
	./$(TARGET) client 9000 payload-5 --wait; \
	wait

clean:
	rm -f $(TARGET)

.PHONY: all run clean
