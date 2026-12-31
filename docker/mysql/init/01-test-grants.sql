-- 首次初始化数据卷时执行；让应用账号能创建和删除 polycoder_test_* 临时测试库。
GRANT ALL PRIVILEGES ON `polycoder\_test\_%`.* TO 'polycoder'@'%';
FLUSH PRIVILEGES;
