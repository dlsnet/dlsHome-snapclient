# The following lines of boilerplate have to be in your project's
# CMakeLists in this exact order for cmake to work correctly
cmake_minimum_required(VERSION 3.5)

include($ENV{IDF_PATH}/tools/cmake/project.cmake)

if(DEFINED ENV{SNAPCLIENT_RELEASE_PROJECT_NAME})
    set(PROJECT_VER "$ENV{SNAPCLIENT_RELEASE_VERSION}")
    project("$ENV{SNAPCLIENT_RELEASE_PROJECT_NAME}")
else()
    project(snapclient)
endif()
