"""渠道 provider 入口脚本集合.

每个渠道一个模块，由 :mod:`zero_agent.extensions.builtin.channels.supervisor`
以 ``python <script>`` 方式独立拉起，因此这里的模块都必须是可直接执行的脚本
（带 ``if __name__ == "__main__"``），而不是被 import 的库。

导入本包本身不会 import 任何渠道 SDK：只有在真正执行某个 provider 脚本时，
对应的第三方库才会被加载。这样未安装某个 SDK 时其它渠道仍可正常使用。
"""
