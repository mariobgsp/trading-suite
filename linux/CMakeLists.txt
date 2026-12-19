cmake_minimum_required(VERSION 3.21)
project(trading-suite-linux LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_AUTOMOC ON)
set(CMAKE_AUTORCC ON)
if(NOT CMAKE_BUILD_TYPE)
  set(CMAKE_BUILD_TYPE Release)
endif()

find_package(Qt6 REQUIRED COMPONENTS Core Gui Network Qml Quick QuickControls2 DBus WebEngineQuick Test)

# Everything but main.cpp, shared by the app and the tests, so each source
# compiles once and a new file in src/ needs no line here.
file(GLOB trading-suite-linux_sources CONFIGURE_DEPENDS src/*.cpp src/*.h)
list(REMOVE_ITEM trading-suite-linux_sources ${CMAKE_SOURCE_DIR}/src/main.cpp)
add_library(trading-suite-linux_core STATIC ${trading-suite-linux_sources})
target_include_directories(trading-suite-linux_core PUBLIC src)
target_link_libraries(trading-suite-linux_core PUBLIC
  Qt6::Core Qt6::Gui Qt6::Network Qt6::Qml Qt6::Quick Qt6::QuickControls2 Qt6::DBus Qt6::WebEngineQuick)
target_compile_options(trading-suite-linux_core PUBLIC -Wall -Wextra)

add_executable(trading-suite-linux src/main.cpp src/resources.qrc)
target_link_libraries(trading-suite-linux PRIVATE trading-suite-linux_core)

# The tests load the real Main.qml, so they carry the resources too.
enable_testing()
add_executable(trading-suite-linux_tests tests/trading-suite-linux_tests.cpp src/resources.qrc)
target_link_libraries(trading-suite-linux_tests PRIVATE trading-suite-linux_core Qt6::Test)
add_test(NAME trading-suite-linux_tests COMMAND trading-suite-linux_tests)
set_tests_properties(trading-suite-linux_tests PROPERTIES ENVIRONMENT "QT_QPA_PLATFORM=offscreen;QTWEBENGINE_DISABLE_SANDBOX=1")

# `cmake --install build --prefix ~/.local` puts the app in the launcher
# before it is packaged; a package installs the same files under /usr.
include(GNUInstallDirs)
install(TARGETS trading-suite-linux RUNTIME DESTINATION ${CMAKE_INSTALL_BINDIR})
install(FILES share/trading-suite-linux.desktop DESTINATION ${CMAKE_INSTALL_DATADIR}/applications)
install(FILES share/trading-suite-linux.svg DESTINATION ${CMAKE_INSTALL_DATADIR}/icons/hicolor/scalable/apps)
install(FILES LICENSE DESTINATION ${CMAKE_INSTALL_DATADIR}/licenses/trading-suite-linux)
