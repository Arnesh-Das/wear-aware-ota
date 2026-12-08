# Top-level ESP-IDF project file.
# Build (with ESP-IDF installed and an ESP32 + W25N01GV wired per the README):
#   idf.py set-target esp32
#   idf.py build flash monitor
cmake_minimum_required(VERSION 3.16)
include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(storage_health_ota)
