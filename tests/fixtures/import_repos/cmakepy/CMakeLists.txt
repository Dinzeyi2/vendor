cmake_minimum_required(VERSION 3.18)
project(cmakepy CXX)
find_package(absl REQUIRED)
add_library(cmakepy src/lib.cpp)
