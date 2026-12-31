pragma solidity 0.4.25;
import "./Helper.sol";
contract Main is Helper {}
pragma solidity ^0.5.0;
contract Later {
    function drain() public { msg.sender.transfer(address(this).balance); }
}
