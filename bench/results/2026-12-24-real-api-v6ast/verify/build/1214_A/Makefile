CXX      := g++
CXXFLAGS := -std=c++17 -O2 -pthread -Wall -Wextra
TARGET   := dss
SRC      := dss.cpp

.PHONY: all clean debug tsan demo

all: $(TARGET)

$(TARGET): $(SRC)
	$(CXX) $(CXXFLAGS) $(SRC) -o $(TARGET)

debug: $(SRC)
	$(CXX) -std=c++17 -O0 -g -pthread -Wall -Wextra $(SRC) -o $(TARGET)

tsan: $(SRC)
	$(CXX) -std=c++17 -O1 -g -fsanitize=thread -pthread $(SRC) -o $(TARGET)_tsan

demo: $(TARGET)
	./demo.sh

clean:
	rm -f $(TARGET) $(TARGET)_tsan
